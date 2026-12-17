#!/usr/bin/env python3
"""
Generic ELMB bring-up and analog read-out over SocketCAN - "elmb-probe".

Where lib/elmbpsu_can.py is about the PSU crate (branches, DO word), this is
about ANY ELMB: find it on the bus, say which physical unit it is, check its
firmware and ADC set-up, read all 64 ADC channels the way the OPC-UA server
does (NMT start + SYNC + TPDO3), decode what it complains about, and turn NTC
thermistor readings into temperatures. Stdlib only, Python 3.6+, no server and
no WinCC OA needed. Everything that can be a function is one, so scripts can
import it:

    from elmb_tools import identify, acquire_tpdo3, channel_stats, ntc_temperature_c

Why each piece exists is in docs/TEMPERATURE.md ("lessons learned"); the short
version of the rules this tool enforces for you:

  * a protected port (can9 - the lab temperature monitor) is never opened;
  * a second CANopen master on a bus corrupts SDO traffic, so anything that
    talks SDO or starts a node first checks that no CanOpenOpcUa server is
    configured on that port (--force to override);
  * a node we start is always put back to PRE-OPERATIONAL, also on Ctrl-C or
    SIGTERM, so a killed run does not leave it half-running;
  * SYNC is sent no faster than one ADC sweep (ELMB_SWEEP_S), because a
    shorter gap returns half-old data and, on the ELMB we tried, split sweeps.

Commands (run "elmb-probe CMD -h"):

    find      scan one or more ports, list nodes with serial + firmware
    info      identity, lab-firmware check, ADC / TPDO3 configuration
    adc       read all 64 channels, statistics, optional NTC temperatures
    emcy      passive listen for emergency frames
    sdo-read  / sdo-write   any object, any node
    ntc       offline: microvolts or ohms -> temperature
"""

import argparse
import json
import math
import os
import re
import signal
import statistics
import struct
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import elmbpsu_can as E  # noqa: E402

# ------------------------------------------------------------------ constants
# The firmware the lab's own config insists on: /opt/labTempMonitor/bin/config.xml
# -> CANopen_def_STDELMB_FOUNDATIONS.xmle, validator assertFirmwareVersionMA446:
# "MA446 ELMBio firmware is necessary for having the lost-RTR firmware bug fixed".
LAB_SW = 875839821          # "MA44"
LAB_SW_MINOR = 909127728    # "0006"

# One ADC sweep over 64 channels. Measured on the PSU ELMB: repeat reads 2 s
# apart were 82 % identical -> a sweep comes round about every 11 s
# (docs/REFERENCE.md section 6, "How long one sweep takes"). Same constant, same
# value, as ELMB_SWEEP_S in tests/crate_scan.py.
ELMB_SWEEP_S = 12.0

# NTC read-out used by the lab temperature monitor (config.xml, LAB_TEMP_n):
#   V    = ADC reading, volts
#   R    = Rseries * V / (Vref - V)          NTC in series with Rseries from Vref
#   1/T  = A + B ln R + C (ln R)^3          Steinhart-Hart, T in kelvin, R in ohm
# With Rseries = 1 Mohm and Vref = 2.5 V a 10 kohm NTC gives ~25 mV at 25 degC.
NTC_SH = (1.129241e-3, 2.341077e-4, 8.775468e-8)
NTC_SERIES_OHM = 1e6
NTC_VREF = 2.5

# ADC set-up registers (0x2100:n) as the lab's own validators describe them
# (CanOpenOpcUa/bin/CIC_TurbineCard_ConfigValidator.xmle): mode 0 = bipolar,
# range 4 = the 5 V range, rate 0 = 15 Hz. mode 1 = unipolar is inferred, not
# documented anywhere we hold.
RANGE_TEXT = {4: "5 V range"}
MODE_TEXT = {0: "bipolar", 1: "unipolar (inferred)"}

ADC_OBJECTS = [
    # name, index, sub, size
    ("aiTransmissionType", 0x1802, 2, 1),
    ("aiEventTimer", 0x1802, 5, 2),
    ("tpdo3CobId", 0x1802, 1, 4),
    ("tpdo3Mapped", 0x1A02, 0, 1),
    ("channelMax", 0x2100, 1, 1),
    ("rate", 0x2100, 2, 1),
    ("range", 0x2100, 3, 1),
    ("mode", 0x2100, 4, 1),
]


# ----------------------------------------------------------------- identity
def ascii32(value):
    """A UInt32 that holds four ASCII characters, little-endian: 875839821 ->
    'MA44'. ELMB firmware, minor version and serial number are all like this."""
    raw = int(value).to_bytes(4, "little")
    return "".join(chr(c) if 32 <= c < 127 else "." for c in raw)


def identify(elmb):
    """Read hardware/firmware/serial. Returns a dict with the raw numbers and
    their ASCII form - the serial is how you tell physical ELMBs apart when the
    same node id turns up on different units, or different ids on the same one."""
    out = {}
    for key in ("hwVersion", "swVersion", "swMinorVersion", "serialNumber"):
        out[key] = elmb.read_named(key)
        out[key + "Text"] = ascii32(out[key])
    out["firmware"] = "%s.%s" % (out["swVersionText"], out["swMinorVersionText"])
    out["serial"] = out["serialNumberText"]
    return out


def firmware_check(ident, want_sw=LAB_SW, want_minor=LAB_SW_MINOR):
    """Compare with what the lab's config requires. Returns (code, text) with
    code in ok / older / newer / family. 'family' means a different firmware
    line altogether (the PSU control ELMB is MA43, the lab temperature ELMBs
    MA44), which is not a fault - the requirement was written for temperature
    ELMBs."""
    want = "%s.%s" % (ascii32(want_sw), ascii32(want_minor))
    if ident["swVersion"] != want_sw:
        return "family", ("%s is a different firmware line from the lab's %s"
                          % (ident["firmware"], want))
    if ident["swMinorVersion"] == want_minor:
        return "ok", "%s matches the lab requirement" % ident["firmware"]
    code = "older" if ident["swMinorVersionText"] < ascii32(want_minor) else "newer"
    return code, ("%s is %s than the lab's %s (the lost-RTR node-guard fix is in "
                  "the lab's)" % (ident["firmware"], code, want))


# ------------------------------------------------------- ADC / TPDO3 set-up
def read_adc_config(elmb):
    """Every register that decides whether and how TPDO3 carries ADC data.
    A register that does not answer is None, with the reason in '_errors'."""
    cfg = {}
    for name, idx, sub, size in ADC_OBJECTS:
        try:
            cfg[name] = int.from_bytes(elmb.sdo_upload(idx, sub, size), "little")
        except E.SdoError as exc:
            cfg[name] = None
            cfg.setdefault("_errors", {})[name] = str(exc)
    return cfg


def adc_config_problems(cfg, node):
    """Things in the configuration that would stop SYNC-driven ADC data."""
    out = []
    if cfg.get("aiTransmissionType") not in (None, 1):
        out.append("0x1802:2 aiTransmissionType = %s, needs 1 (SYNC): no ADC data "
                   "arrives on SYNC. Set it with sdo-write, or use the SDO model"
                   % cfg["aiTransmissionType"])
    if cfg.get("channelMax") == 0:
        out.append("0x2100:1 channelMax = 0: the ADC scans no channels")
    cob = cfg.get("tpdo3CobId")
    if cob is not None:
        if cob & 0x80000000:
            out.append("TPDO3 COB-ID 0x%X has bit 31 set: TPDO3 is disabled" % cob)
        elif (cob & 0x7FF) != E.TPDO3_BASE + node:
            out.append("TPDO3 COB-ID is 0x%X, expected 0x%X for node %d: the server's "
                       "TPDO3 model will not match" % (cob & 0x7FF, E.TPDO3_BASE + node, node))
    if cfg.get("tpdo3Mapped") == 0:
        out.append("0x1A02:0 = 0: TPDO3 maps nothing")
    for name in cfg.get("_errors", {}):
        out.append("%s did not answer: %s" % (name, cfg["_errors"][name]))
    return out


def describe_adc(cfg):
    bits = []
    if cfg.get("channelMax") is not None:
        bits.append("%d channels" % cfg["channelMax"])
    if cfg.get("rate") is not None:
        bits.append("rate %d%s" % (cfg["rate"], " (15 Hz)" if cfg["rate"] == 0 else ""))
    if cfg.get("range") is not None:
        bits.append("range %d%s" % (cfg["range"],
                                    " (%s)" % RANGE_TEXT[cfg["range"]] if cfg["range"] in RANGE_TEXT else ""))
    if cfg.get("mode") is not None:
        bits.append("mode %d%s" % (cfg["mode"],
                                   " (%s)" % MODE_TEXT[cfg["mode"]] if cfg["mode"] in MODE_TEXT else ""))
    return ", ".join(bits)


# ------------------------------------------------------ emergency + ADC flag
def decode_emcy(data):
    """Decode an ELMB emergency frame (COB-ID 0x80 + node, 8 data bytes):
    error code (2, little-endian), error register (1), 5 manufacturer bytes.
    The one meaning we hold a source for is 0x5000 with first manufacturer byte
    0x01: fwElmb's fwElmb_monitorElmbEMCbk() reads it as an analog-input fault
    and marks every AI channel from the number in the second manufacturer byte
    upwards invalid. Seen on a real ELMB 2026-12-17 as '00 50 90 01 00 00 00 80'
    together with NO TPDO3 data at all."""
    if len(data) < 8:
        return {"raw": bytes(data).hex(), "text": "short emergency frame"}
    code = data[0] | (data[1] << 8)
    reg = data[2]
    mfr = list(data[3:8])
    text = "error code 0x%04X, register 0x%02X, manufacturer bytes %s" % (
        code, reg, " ".join("%02X" % b for b in mfr))
    if code == 0x5000 and mfr[0] == 0x01:
        text += (" -> analog-input (ADC) hardware fault: AI channels >= %d invalid. "
                 "Suspect the ELMB's analog supply / ADC, not the sensors" % mfr[1])
    elif code == 0x5000:
        text += " -> device hardware error"
    return {"raw": bytes(data).hex(), "code": code, "register": reg,
            "manufacturer": mfr, "text": text}


def adc_flag_text(flag):
    """The status byte that rides with every TPDO3 value. The lab's own
    calculated variables accept a reading when adcFlag < 128, so bit 7 is the
    'do not trust this value' bit. 9 is what a normally converting channel shows
    on the ELMBs we have seen; 137 (= 128 + 9) was an invalid/zero reading."""
    return "ok" if flag < 128 else "INVALID (bit 7 set)"


# ------------------------------------------------------------------- NTC maths
def ntc_resistance(uv, series_ohm=NTC_SERIES_OHM, vref=NTC_VREF):
    """NTC resistance in ohm from the ADC reading in microvolts; None if the
    reading is outside (0, vref) and so cannot come from this divider."""
    v = uv * 1e-6
    if v <= 0 or v >= vref:
        return None
    return series_ohm * v / (vref - v)


def ntc_temperature_c(uv, series_ohm=NTC_SERIES_OHM, vref=NTC_VREF, sh=NTC_SH):
    """Temperature in degC with the lab's Steinhart-Hart coefficients; None if
    the reading cannot be a thermistor (<= 0 or >= vref)."""
    r = ntc_resistance(uv, series_ohm, vref)
    if r is None:
        return None
    ln = math.log(r)
    return 1.0 / (sh[0] + sh[1] * ln + sh[2] * ln ** 3) - 273.15


def ntc_expected_uv(r_ohm, series_ohm=NTC_SERIES_OHM, vref=NTC_VREF):
    """What the ADC should read for an NTC of r_ohm - use it with a multimeter
    reading of the sensor to predict the readout before connecting anything."""
    return vref * r_ohm / (r_ohm + series_ohm) * 1e6


# ------------------------------------------------ is somebody else a master?
# A server started without --config_file reads config.xml from beside its binary.
# Another user's process hides /proc/<pid>/exe and cwd, so for the one we know
# about (the lab temperature monitor, HANDOFF.md section 4) the location is
# written down; for any other absolute argv[0] it is the binary's directory.
KNOWN_DEFAULT_CONFIGS = {"labTempMonitor": "/opt/labTempMonitor/bin/config.xml"}


def default_config_for(argv0):
    """Config file a CanOpenOpcUa process falls back to when started without
    --config_file, or None if it cannot be worked out."""
    name = os.path.basename(argv0)
    if name in KNOWN_DEFAULT_CONFIGS:
        return KNOWN_DEFAULT_CONFIGS[name]
    if os.path.isabs(argv0):
        return os.path.join(os.path.dirname(argv0), "config.xml")
    return None


def running_servers():
    """Every CanOpenOpcUa process whose command line we can read:
    [{'pid', 'config', 'ports'}]. 'ports' is the list of Bus/@port values in
    its config file, or None when the file could not be read (another user's
    relative path, no permission). /proc/<pid>/cmdline is world-readable, so
    this sees other users' servers too - which is the point on a shared host."""
    found = []
    try:
        entries = os.listdir("/proc")
    except OSError:
        return found
    for ent in entries:
        if not ent.isdigit():
            continue
        try:
            with open("/proc/%s/cmdline" % ent, "rb") as fh:
                argv = [a.decode("utf-8", "replace") for a in fh.read().split(b"\0") if a]
        except OSError:
            continue
        if not argv or not any(k in os.path.basename(argv[0])
                               for k in ("CanOpenOpcUa", "labTempMonitor")):
            continue
        cfg = None
        for i, a in enumerate(argv):
            if a in ("--config_file", "-config_file") and i + 1 < len(argv):
                cfg = argv[i + 1]
            elif a.startswith("--config_file="):
                cfg = a.split("=", 1)[1]
        if cfg is None:
            cfg = default_config_for(argv[0])
        ports = None
        if cfg:
            path = cfg
            if not os.path.isabs(path):
                try:
                    path = os.path.join(os.readlink("/proc/%s/cwd" % ent), cfg)
                except OSError:
                    path = None
            try:
                with open(path) as fh:
                    text = re.sub(r"<!--.*?-->", "", fh.read(), flags=re.S)
                ports = re.findall(r'<Bus\b[^>]*?\bport\s*=\s*"([^"]+)"', text, flags=re.S)
            except (OSError, TypeError):
                ports = None
        found.append({"pid": int(ent), "config": cfg, "ports": ports})
    return found


def servers_on(iface, servers=None):
    """(conflicts, unknown): servers known to be configured on iface, and
    servers whose config we could not read (they might be)."""
    servers = running_servers() if servers is None else servers
    conflicts = [s for s in servers if s["ports"] is not None and iface in s["ports"]]
    unknown = [s for s in servers if s["ports"] is None]
    return conflicts, unknown


def require_no_master(iface, force=False, servers=None, out=sys.stderr):
    """Exit unless it is safe to act as CANopen master on iface. Two masters on
    one bus corrupt each other's SDO transfers and each answers the other's
    SYNC/NMT. docs/QUICKSTART.md step 4: while a server runs, only scan and dump
    are safe."""
    conflicts, unknown = servers_on(iface, servers)
    for s in conflicts:
        msg = ("a CanOpenOpcUa server (pid %d, %s) is configured on %s - a second "
               "CANopen master would collide with it" % (s["pid"], s["config"], iface))
        if force:
            print("warning: " + msg + " (--force given)", file=out)
        else:
            sys.exit("error: " + msg + ".\n       stop that server first (kill %d if "
                     "it is yours), or pass --force if you are sure." % s["pid"])
    for s in unknown:
        print("warning: CanOpenOpcUa pid %d runs here and its config could not be "
              "read, so it may be using %s" % (s["pid"], iface), file=out)


# ---------------------------------------------------------- TPDO3 acquisition
class Acquisition(object):
    """Result of acquire_tpdo3(): per-channel value (microvolt, signed) and
    flag lists, one entry per sweep that carried that channel."""

    def __init__(self, node, channels):
        self.node = node
        self.values = [[] for _ in range(channels)]
        self.flags = [[] for _ in range(channels)]
        self.frames_per_round = []
        self.emcy = []          # decoded dicts, every emergency frame seen
        self.tpdo1 = set()      # distinct TPDO1 payloads (digital inputs), hex
        self.interrupted = False
        self.final_state = None  # NMT state byte after we put the node back


class _Interrupt(KeyboardInterrupt):
    pass


def _raise_interrupt(signum, frame):
    raise _Interrupt()


def acquire_tpdo3(bus, node, rounds=4, gap=ELMB_SWEEP_S, settle=0.5, channels=64,
                  progress=None):
    """What the OPC-UA server does, without it: NMT start the node, then
    `rounds` times send SYNC and collect the TPDO3 frames that follow for `gap`
    seconds. Always puts the node back to PRE-OPERATIONAL - on normal exit, on
    Ctrl-C and on SIGTERM. Returns an Acquisition.

    gap should be at least one ADC sweep (ELMB_SWEEP_S): SYNC at 4 s spacing was
    seen to return the 64 channels split as alternating bursts of 40 and 24
    frames, and the values in them were largely repeats."""
    el = E.Elmb(bus, node)
    acq = Acquisition(node, channels)
    cob3 = E.TPDO3_BASE + node
    emcy_cob = E.EMCY_BASE + node
    tpdo1_cob = E.TPDO1_BASE + node
    try:
        previous = signal.signal(signal.SIGTERM, _raise_interrupt)
    except ValueError:          # not the main thread
        previous = None
    try:
        el.nmt(E.NMT_START)
        time.sleep(settle)
        for r in range(rounds):
            bus.send(E.SYNC_COB, b"")
            end = time.monotonic() + gap
            n = 0
            while True:
                got = bus.recv(end)
                if got is None:
                    break
                cob, data, rtr = got
                if rtr:
                    continue
                if cob == cob3 and len(data) >= 6 and data[0] < channels:
                    ch = data[0]
                    acq.values[ch].append(struct.unpack("<i", bytes(data[2:6]))[0])
                    acq.flags[ch].append(data[1])
                    n += 1
                elif cob == emcy_cob and len(data) == 8:
                    acq.emcy.append(decode_emcy(data))
                elif cob == tpdo1_cob:
                    acq.tpdo1.add(bytes(data).hex())
            acq.frames_per_round.append(n)
            if progress:
                progress(r, n)
    except KeyboardInterrupt:
        acq.interrupted = True
    finally:
        try:
            el.nmt(E.NMT_PREOP)
            time.sleep(settle)
            state = el.guard()
            acq.final_state = None if state is None else state & 0x7F
        finally:
            if previous is not None:
                signal.signal(signal.SIGTERM, previous)
    return acq


def channel_stats(acq, quiet_uv=200.0, zero_uv=1000.0):
    """Per-channel summary and a state:

        no-data     nothing arrived for the channel
        invalid     every sample carried the error bit (adcFlag >= 128)
        pinned-low  quiet (stdev <= quiet_uv) and within zero_uv of 0 V:
                    shorted to ground, or a sensor with no excitation
        steady      quiet and clearly non-zero: a driven, stable signal - what a
                    thermistor looks like
        floating    everything else: an open input picking up noise
    """
    out = []
    for ch in range(len(acq.values)):
        v, f = acq.values[ch], acq.flags[ch]
        if not v:
            out.append({"ch": ch, "n": 0, "state": "no-data"})
            continue
        mean, sd = statistics.mean(v), statistics.pstdev(v)
        bad = sum(1 for x in f if x >= 128)
        if bad == len(f):
            state = "invalid"
        elif sd <= quiet_uv:
            state = "pinned-low" if abs(mean) <= zero_uv else "steady"
        else:
            state = "floating"
        out.append({"ch": ch, "n": len(v), "mean_uv": mean, "stdev_uv": sd,
                    "min_uv": min(v), "max_uv": max(v), "flags": sorted(set(f)),
                    "flagged": bad, "state": state})
    return out


def judge_sensors(stats, expect):
    """Do the channels you wired stand out from the open ones, and how? Returns
    (code, text). The patterns are the ones met on 2026-12-17 and are listed in
    docs/TEMPERATURE.md."""
    mine = [stats[c] for c in expect if c < len(stats)]
    states = set(s["state"] for s in mine)
    if states == {"no-data"}:
        return "no-data", ("no TPDO3 data from the node: check 'info' for the SYNC/TPDO3 "
                           "configuration and the emergency frames - an ADC fault sends "
                           "emergencies instead of data")
    if states == {"invalid"}:
        return "invalid", "every sample carries the error flag: the ADC reports these channels invalid"
    if states == {"steady"}:
        return "ok", "sensor channels are steady and non-zero, unlike the open channels"
    if states == {"pinned-low"}:
        return "pinned-low", ("sensor channels sit near 0 V and are very quiet: the thermistors pull the "
                              "input to ground, so no excitation reaches them (a short, a missing bias "
                              "supply, or a faulty ELMB - the 2026-12-17 node-30 signature)")
    if states == {"floating"}:
        return "floating", ("sensor channels behave like the open channels: sensors not connected, "
                            "or on other channels")
    return "mixed", "sensor channels disagree with each other: " + ", ".join(
        "ch%d %s" % (s["ch"], s["state"]) for s in mine)


# ------------------------------------------------------------------- helpers
def parse_channels(spec, limit=64):
    """'0-3', '0,2,5', '0-3,8', 'all' -> sorted list, validated against limit."""
    if spec is None:
        return []
    if str(spec).strip().lower() == "all":
        return list(range(limit))
    out = set()
    for part in str(spec).split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            a, b = part.split("-", 1)
            out.update(range(int(a), int(b) + 1))
        else:
            out.add(int(part))
    bad = [c for c in out if not 0 <= c < limit]
    if bad:
        raise ValueError("channel(s) %s outside 0..%d" % (sorted(bad), limit - 1))
    return sorted(out)


def link_state(iface):
    """'up', 'down', 'missing' (or whatever the kernel says) for a CAN port."""
    path = "/sys/class/net/%s/operstate" % iface
    try:
        with open(path) as fh:
            return fh.read().strip()
    except OSError:
        return "missing"


def _open(iface, timeout):
    if not iface:
        sys.exit("error: name the CAN port with --iface (or CAN_PSU_IFACE=canNN)")
    return E.CanBus(iface, timeout=timeout)


def _need_node(args):
    if not args.node:
        sys.exit("error: this command needs --node N (run 'elmb-probe find --iface canNN' to see ids)")


# ------------------------------------------------------------------- commands
def cmd_find(args):
    ifaces = [x for x in re.split(r"[,\s]+", args.ifaces or os.environ.get("CAN_PSU_IFACES", "")) if x]
    if not ifaces:
        sys.exit("error: name the port(s): elmb-probe find --ifaces can13,can15\n"
                 "       (run ./tests/can_diag.py first; a port that is IN USE is not yours)")
    lo, hi = (int(x) for x in args.range.split("-"))
    servers = running_servers()
    result = {}
    for iface in ifaces:
        if iface in E.protected_ifaces():
            print("%s: PROTECTED, skipped" % iface)
            continue
        state = link_state(iface)
        if state in ("missing", "down"):
            hint = ("no such interface" if state == "missing" else
                    "link is DOWN - bring it up first (needs root): elmbpsu-can --iface %s linkup" % iface)
            print("%s: %s" % (iface, hint))
            continue
        conflicts, unknown = servers_on(iface, servers)
        bus = E.CanBus(iface, timeout=1.0)
        nodes = E.scan_bus(bus, range(lo, hi + 1), timeout=args.scan_timeout)
        # Reading identity is SDO, i.e. acting as a master: only when none runs here.
        can_read = not args.no_identify and (not conflicts or args.force)
        print("%s (%s)%s" % (iface, state, "" if can_read or args.no_identify else
              "   [a server is configured here: scan only, no SDO identity reads]"))
        entries = []
        if not nodes:
            print("  no node answered - check bitrate, wiring, terminators, power")
        for node, st in nodes:
            e = {"node": node, "state": E.NMT_STATE_NAMES.get(st, hex(st))}
            line = "  node %3d (0x%02X)  %-16s" % (node, node, e["state"])
            if can_read:
                try:
                    ident = identify(E.Elmb(bus, node, timeout=1.0))
                    code, _ = firmware_check(ident)
                    e.update(firmware=ident["firmware"], serial=ident["serial"],
                             hw=ident["hwVersionText"], lab_firmware=code)
                    line += "  fw %s  serial %s  hw %s  lab-fw: %s" % (
                        ident["firmware"], ident["serial"], ident["hwVersionText"], code)
                except E.SdoError as exc:
                    line += "  (identity read failed: %s)" % exc
            print(line)
            entries.append(e)
        result[iface] = entries
    if args.json:
        print(json.dumps(result, indent=2))
    return 0 if any(result.values()) else 1


def cmd_info(args):
    _need_node(args)
    require_no_master(args.iface, args.force)
    bus = _open(args.iface, args.timeout)
    elmb = E.Elmb(bus, args.node, timeout=args.timeout)
    ident = identify(elmb)
    fw_code, fw_text = firmware_check(ident)
    cfg = read_adc_config(elmb)
    problems = adc_config_problems(cfg, args.node)
    if args.json:
        print(json.dumps({"identity": ident, "lab_firmware": [fw_code, fw_text],
                          "adc_config": cfg, "problems": problems}, indent=2))
        return 1 if problems else 0
    print("node %d (0x%02X) on %s" % (args.node, args.node, args.iface))
    print("  firmware   %s   (hw %s)" % (ident["firmware"], ident["hwVersionText"]))
    print("  serial     %s  (%d)" % (ident["serial"], ident["serialNumber"]))
    print("  lab check  %s: %s" % (fw_code, fw_text))
    print("  ADC        %s" % (describe_adc(cfg) or "unreadable"))
    print("  TPDO3      %s, COB-ID %s, %s mapped" % (
        "SYNC" if cfg.get("aiTransmissionType") == 1 else "type %s" % cfg.get("aiTransmissionType"),
        "0x%X" % cfg["tpdo3CobId"] if cfg.get("tpdo3CobId") is not None else "?",
        cfg.get("tpdo3Mapped")))
    for p in problems:
        print("  PROBLEM    " + p)
    if not problems:
        print("  configuration looks right for SYNC-driven TPDO3 read-out")
    return 1 if problems else 0


def _progress(r, n):
    print("  sweep %d: %d TPDO3 frames%s" % (r + 1, n, "" if n else "   <-- none"), flush=True)


def cmd_adc(args):
    _need_node(args)
    require_no_master(args.iface, args.force)
    bus = _open(args.iface, args.timeout)
    elmb = E.Elmb(bus, args.node, timeout=args.timeout)
    if args.gap < ELMB_SWEEP_S and not args.json:
        print("note: --gap %.1f s is shorter than one ADC sweep (%.0f s): consecutive sweeps "
              "will share conversions and may arrive split" % (args.gap, ELMB_SWEEP_S))
    cfg = read_adc_config(elmb)
    problems = adc_config_problems(cfg, args.node)
    if not args.json:
        print("node %d on %s: %s" % (args.node, args.iface, describe_adc(cfg) or "ADC config unreadable"))
        for p in problems:
            print("  PROBLEM: " + p)
        print("reading %d sweeps, %.0f s apart (node is put back to PRE-OPERATIONAL afterwards)"
              % (args.rounds, args.gap), flush=True)
    acq = acquire_tpdo3(bus, args.node, rounds=args.rounds, gap=args.gap,
                        progress=None if args.json else _progress)
    stats = channel_stats(acq, args.quiet_uv, args.zero_uv)
    show = parse_channels(args.show)
    expect = parse_channels(args.expect)
    ntc = parse_channels(args.ntc) if args.ntc else expect
    verdict = judge_sensors(stats, expect) if expect else None
    temps = {}
    for ch in ntc:
        s = stats[ch]
        if s["n"]:
            temps[ch] = {"mean_uv": s["mean_uv"],
                         "ohm": ntc_resistance(s["mean_uv"], args.series_ohm, args.vref),
                         "celsius": ntc_temperature_c(s["mean_uv"], args.series_ohm, args.vref)}
    full = any(n >= 64 for n in acq.frames_per_round)
    code = 0
    if not any(acq.frames_per_round) or acq.emcy or acq.interrupted or (verdict and verdict[0] != "ok"):
        code = 1
    if args.json:
        print(json.dumps({"node": args.node, "iface": args.iface, "adc_config": cfg,
                          "problems": problems, "frames_per_round": acq.frames_per_round,
                          "emcy": acq.emcy, "interrupted": acq.interrupted,
                          "final_state": acq.final_state, "stats": stats,
                          "temperatures": temps,
                          "verdict": list(verdict) if verdict else None}, indent=2))
        return code
    print("node left in NMT state %s%s" % (
        {127: "PRE-OPERATIONAL", 5: "OPERATIONAL", 4: "STOPPED"}.get(acq.final_state, acq.final_state),
        "   (interrupted)" if acq.interrupted else ""))
    if acq.emcy:
        print("EMERGENCY frames from the node (%d, %d distinct):" % (
            len(acq.emcy), len(set(e["raw"] for e in acq.emcy))))
        for e in {e["raw"]: e for e in acq.emcy}.values():
            print("  " + e["text"])
    if not any(acq.frames_per_round):
        print("NO TPDO3 frames at all. With emergencies above, that is an ADC fault; otherwise "
              "run 'elmb-probe info' and look at PROBLEM lines.")
    elif not full:
        print("note: no sweep delivered all 64 channels - frames arrive split across SYNCs; "
              "use a longer --gap")
    if any(acq.tpdo1):
        print("TPDO1 (digital inputs) payloads: %s" % ", ".join(sorted(acq.tpdo1)))
    if show and any(s["n"] for s in stats):
        print("\n  ch      n   mean_uV  stdev_uV    min_uV    max_uV  state        flags")
        for ch in show:
            s = stats[ch]
            if not s["n"]:
                print("  %2d      0   no data" % ch)
                continue
            print("  %2d  %5d  %9.0f  %8.0f  %8d  %8d  %-11s  %s" % (
                ch, s["n"], s["mean_uv"], s["stdev_uv"], s["min_uv"], s["max_uv"], s["state"],
                ",".join("%d" % f for f in s["flags"]) + (" (%d flagged)" % s["flagged"] if s["flagged"] else "")))
    others = [s for s in stats if s["n"] and s["ch"] not in (expect or [])]
    if expect and others:
        by = {}
        for s in others:
            by[s["state"]] = by.get(s["state"], 0) + 1
        print("  all other channels: " + ", ".join("%d %s" % (v, k) for k, v in sorted(by.items())))
    if temps:
        print("\n  NTC read-out (series %.0f ohm, Vref %.2f V):" % (args.series_ohm, args.vref))
        for ch, t in sorted(temps.items()):
            if t["celsius"] is None:
                print("    ch%-2d  %9.0f uV   not a valid thermistor reading" % (ch, t["mean_uv"]))
            else:
                print("    ch%-2d  %9.0f uV  %9.0f ohm  %7.2f degC" % (ch, t["mean_uv"], t["ohm"], t["celsius"]))
    if verdict:
        print("\n  verdict: %s - %s" % verdict)
    return code


def cmd_emcy(args):
    bus = _open(args.iface, args.timeout)
    end = time.monotonic() + args.seconds
    seen = 0
    print("listening on %s for %.0f s (passive, nothing transmitted) ..." % (args.iface, args.seconds))
    while True:
        got = bus.recv(end)
        if got is None:
            break
        cob, data, rtr = got
        if 0x81 <= cob <= 0xFF and not rtr and len(data) == 8:
            if args.node and cob != E.EMCY_BASE + args.node:
                continue
            seen += 1
            print("node %3d: %s" % (cob - E.EMCY_BASE, decode_emcy(data)["text"]))
    print("%d emergency frame(s)" % seen)
    return 0


def cmd_sdo_read(args):
    _need_node(args)
    require_no_master(args.iface, args.force)
    bus = _open(args.iface, args.timeout)
    elmb = E.Elmb(bus, args.node, timeout=args.timeout)
    raw = elmb.sdo_upload(args.index, args.sub, args.size)
    val = int.from_bytes(raw, "little", signed=args.signed)
    print("0x%04X:%d = %d (0x%X)  raw %s" % (args.index, args.sub, val, val & ((1 << (8 * len(raw))) - 1), raw.hex()))
    return 0


def cmd_sdo_write(args):
    _need_node(args)
    if not args.yes:
        sys.exit("error: sdo-write changes the ELMB's configuration - add --yes to confirm.\n"
                 "       It stays volatile (lost at power-up) unless you also pass --store.")
    require_no_master(args.iface, args.force)
    bus = _open(args.iface, args.timeout)
    elmb = E.Elmb(bus, args.node, timeout=args.timeout)
    before = int.from_bytes(elmb.sdo_upload(args.index, args.sub, args.size), "little")
    elmb.sdo_download(args.index, args.sub, args.value, args.size)
    after = int.from_bytes(elmb.sdo_upload(args.index, args.sub, args.size), "little")
    print("0x%04X:%d  %d -> %d (read back %d)%s" % (
        args.index, args.sub, before, args.value, after, "" if after == args.value else "   MISMATCH"))
    if args.store:
        elmb.sdo_download(0x1010, 1, 0x65766173, 4)   # "save"
        print("stored to EEPROM via 0x1010:01")
    return 0 if after == args.value else 1


def cmd_ntc(args):
    if args.ohm is not None:
        uv = ntc_expected_uv(args.ohm, args.series_ohm, args.vref)
        print("%.0f ohm in series with %.0f ohm from %.2f V  ->  ADC reads %.0f uV (%.2f mV), %.2f degC"
              % (args.ohm, args.series_ohm, args.vref, uv, uv / 1000.0,
                 ntc_temperature_c(uv, args.series_ohm, args.vref)))
        return 0
    for s in args.uv:
        t = ntc_temperature_c(s, args.series_ohm, args.vref)
        r = ntc_resistance(s, args.series_ohm, args.vref)
        if t is None:
            print("%10.0f uV  not a valid thermistor reading (needs 0 < V < %.2f V)" % (s, args.vref))
        else:
            print("%10.0f uV  %9.0f ohm  %7.2f degC" % (s, r, t))
    return 0


# ---------------------------------------------------------------------- main
def build_parser():
    p = argparse.ArgumentParser(
        prog="elmb-probe", description="Generic ELMB bring-up and analog read-out over SocketCAN.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="Protected ports (never opened): %s. Override with CAN_PSU_PROTECTED."
               % ",".join(sorted(E.protected_ifaces()) or ["none"]))
    p.add_argument("--iface", default=os.environ.get("CAN_PSU_IFACE"),
                   help="SocketCAN port (default: $CAN_PSU_IFACE)")
    p.add_argument("--node", type=lambda x: int(x, 0), default=None, help="ELMB node id (decimal or 0x..)")
    p.add_argument("--timeout", type=float, default=1.0, help="SDO timeout, seconds")
    p.add_argument("--force", action="store_true",
                   help="act even if a CanOpenOpcUa server is configured on this port")
    p.add_argument("--json", action="store_true", help="machine-readable output")
    sub = p.add_subparsers(dest="cmd", required=True)

    s = sub.add_parser("find", help="scan port(s) for nodes; show serial + firmware of each")
    s.add_argument("--ifaces", help="comma list, e.g. can13,can15 (default: $CAN_PSU_IFACES)")
    s.add_argument("--range", default="1-127", help="node id range to probe")
    s.add_argument("--scan-timeout", type=float, default=0.05)
    s.add_argument("--no-identify", action="store_true", help="scan only, no SDO reads")

    sub.add_parser("info", help="identity, lab-firmware check, ADC / TPDO3 configuration")

    s = sub.add_parser("adc", help="read all 64 channels via SYNC + TPDO3")
    s.add_argument("--rounds", type=int, default=4)
    s.add_argument("--gap", type=float, default=ELMB_SWEEP_S,
                   help="seconds between SYNCs (default %.0f = one ADC sweep)" % ELMB_SWEEP_S)
    s.add_argument("--show", default="0-11", help="channels to tabulate (default 0-11, or 'all')")
    s.add_argument("--expect", help="channels you wired sensors to, e.g. 0-3: adds a verdict "
                                    "on whether they stand out from the open ones")
    s.add_argument("--ntc", help="channels holding NTC thermistors (default: --expect)")
    s.add_argument("--series-ohm", type=float, default=NTC_SERIES_OHM)
    s.add_argument("--vref", type=float, default=NTC_VREF)
    s.add_argument("--quiet-uv", type=float, default=200.0, help="stdev below this counts as steady")
    s.add_argument("--zero-uv", type=float, default=1000.0, help="|mean| below this counts as 0 V")

    s = sub.add_parser("emcy", help="passive: print emergency frames for a while")
    s.add_argument("--seconds", type=float, default=15.0)

    s = sub.add_parser("sdo-read", help="read one object")
    s.add_argument("index", type=lambda x: int(x, 0))
    s.add_argument("sub", type=lambda x: int(x, 0))
    s.add_argument("--size", type=int, default=4, help="bytes expected (1,2,4)")
    s.add_argument("--signed", action="store_true")

    s = sub.add_parser("sdo-write", help="write one object (needs --yes)")
    s.add_argument("index", type=lambda x: int(x, 0))
    s.add_argument("sub", type=lambda x: int(x, 0))
    s.add_argument("value", type=lambda x: int(x, 0))
    s.add_argument("--size", type=int, default=1, help="bytes (1,2,4)")
    s.add_argument("--yes", action="store_true")
    s.add_argument("--store", action="store_true", help="also save to EEPROM (0x1010:01)")

    s = sub.add_parser("ntc", help="offline: microvolts (or --ohm) -> temperature")
    s.add_argument("uv", nargs="*", type=float, help="ADC readings in microvolts")
    s.add_argument("--ohm", type=float, help="instead: predict the ADC reading for this NTC resistance")
    s.add_argument("--series-ohm", type=float, default=NTC_SERIES_OHM)
    s.add_argument("--vref", type=float, default=NTC_VREF)
    return p


def main(argv=None):
    args = build_parser().parse_args(argv)
    try:
        if args.cmd == "ntc" and args.ohm is None and not args.uv:
            sys.exit("error: give ADC readings in microvolts, or --ohm")
        handler = {"find": cmd_find, "info": cmd_info, "adc": cmd_adc, "emcy": cmd_emcy,
                   "sdo-read": cmd_sdo_read, "sdo-write": cmd_sdo_write, "ntc": cmd_ntc}[args.cmd]
        return handler(args)
    except E.SdoError as exc:
        sys.exit("error: %s" % exc)
    except ValueError as exc:
        sys.exit("error: %s" % exc)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
