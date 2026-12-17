#!/usr/bin/env python3
"""Offline self-test: simulates an ELMB responder so the CANopen encode/decode,
branch mapping and unit conversions can be exercised without hardware, and
feeds synthetic 64-channel scans to tests/crate_scan.py so its slot-occupancy
verdicts are pinned to the readings that should produce them.

Run it as "elmbpsu-selftest" after "source .venv/bin/activate" - the venv is
what puts lib/ on the import path.  ./setup.sh runs it too."""
import struct, sys

try:
    import elmbpsu_can as t
except ImportError:
    sys.exit("cannot import elmbpsu_can from lib/ - activate the venv first:\n"
             "    source .venv/bin/activate && elmbpsu-selftest\n"
             "(build it with ./setup.sh if it is not there yet)")

NODE = 63

class FakeElmbBus:
    """Answers SDO requests like an ELMBio with ports A and C as outputs."""
    def __init__(self):
        self.port_c = 0x00
        self.port_a = 0x00
        self.rpdo_frames = []
        self.od = {(0x1009, 0): (4, 0x00010002),
                   (0x100A, 0): (4, int.from_bytes(b"MA44", "little")),
                   (0x100A, 1): (4, int.from_bytes(b"6ELM", "little")),
                   (0x3100, 0): (4, 123456),
                   (0x100C, 0): (2, 10000),
                   (0x100D, 0): (1, 3),
                   (0x2300, 0): (1, 0x00),
                   (0x6208, 1): (1, 0xFF),
                   (0x6208, 2): (1, 0xFF)}
        self._pending = None
    def send(self, cob, data=b"", rtr=False):
        if cob == t.NMT_ERR_BASE + NODE and rtr:
            self._pending = (cob, bytes([0x05]), False); return
        if cob == t.RPDO1_BASE + NODE:
            self.rpdo_frames.append(data)
            self.port_c, self.port_a = data[0], data[1]; return
        if cob == t.NMT_COB:
            return
        if cob != t.SDO_RX_BASE + NODE:
            return
        cmd, index, sub = struct.unpack("<BHB", data[:4])
        tx = t.SDO_TX_BASE + NODE
        if (cmd & 0xE0) == 0x40:                       # upload
            if (index, sub) == (0x6200, 1): size, val = 1, self.port_c
            elif (index, sub) == (0x6200, 2): size, val = 1, self.port_a
            elif index == 0x2404:                      # AI: 12.0 V / 20 mA branch
                ch = sub - 1
                val = 120000 if ch % 8 < 4 else 2502500   # 0-3 volts, 4-7 currents
                self._pending = (tx, struct.pack("<BHB i", 0x43, index, sub, val), False); return
            elif (index, sub) in self.od: size, val = self.od[(index, sub)]
            else:
                self._pending = (tx, struct.pack("<BHB I", 0x80, index, sub, 0x06020000), False); return
            scs = 0x43 | ((4 - size) << 2)
            self._pending = (tx, struct.pack("<BHB", scs, index, sub)
                             + val.to_bytes(4, "little"), False); return
        if (cmd & 0xE0) == 0x20:                       # download
            n = (cmd >> 2) & 3; size = 4 - n
            val = int.from_bytes(data[4:4 + size], "little")
            if index == 0x6220:
                bit = sub - 1
                if bit < 8:
                    self.port_c = (self.port_c | (1 << bit)) if val else (self.port_c & ~(1 << bit))
                else:
                    bit -= 8
                    self.port_a = (self.port_a | (1 << bit)) if val else (self.port_a & ~(1 << bit))
            else:
                self.od[(index, sub)] = (size, val)
            self._pending = (tx, struct.pack("<BHB4x", 0x60, index, sub), False)
    def recv(self, deadline):
        p, self._pending = self._pending, None; return p
    def wait_for(self, cob, timeout):
        got = self.recv(0)
        return got[1] if got and got[0] == cob else None

fails = []
def check(label, got, want):
    ok = got == want
    print(f"  {'PASS' if ok else 'FAIL'}  {label}: {got!r}" + ("" if ok else f" != {want!r}"))
    if not ok: fails.append(label)

bus = FakeElmbBus()
elmb = t.Elmb(bus, NODE)

print("SDO reads")
check("hwVersion", elmb.read_named("hwVersion"), 0x00010002)
check("serialNumber", elmb.read_named("serialNumber"), 123456)
check("dioOutputMaskC", elmb.read_named("dioOutputMaskC"), 0xFF)
check("swVersion bytes", elmb.read_named("swVersion").to_bytes(4, "little"), b"MA44")

print("branch -> bit mapping via RPDO1 (byte0=portC, byte1=portA)")
elmb.write_do_word_rpdo(1 << 0)
check("branch 0  -> portC bit0", (bus.port_c, bus.port_a), (0x01, 0x00))
elmb.write_do_word_rpdo(1 << 8)
check("branch 8  -> portA bit0", (bus.port_c, bus.port_a), (0x00, 0x01))
elmb.write_do_word_rpdo(1 << 15)
check("branch 15 -> portA bit7", (bus.port_c, bus.port_a), (0x00, 0x80))
elmb.write_do_word_rpdo(0xFFFF)
check("all on read-back word", elmb.read_do_word(), 0xFFFF)

print("branch -> bit mapping via bitwise SDO 0x6220")
elmb.write_do_word_rpdo(0x0000)
elmb.write_do_bit_sdo(3, 1)
check("branch 3  -> portC bit3", (bus.port_c, bus.port_a), (0x08, 0x00))
elmb.write_do_bit_sdo(9, 1)
check("branch 9  -> portA bit1", (bus.port_c, bus.port_a), (0x08, 0x02))
check("word read-back", elmb.read_do_word(), (1 << 3) | (1 << 9))

print("analog-input channel map (fwElmbPSU_createMonitorChannel)")
expected = {0: (0, 1, 4, 5), 1: (2, 3, 6, 7), 2: (8, 9, 12, 13),
            3: (10, 11, 14, 15), 15: (58, 59, 62, 63)}
for b, want in expected.items():
    base = (b * 4) - (2 * (b % 2))
    check(f"branch {b} (CANV,ADV,CANI,ADI)", (base, base + 1, base + 4, base + 5), want)
check("all 64 channels used exactly once",
      sorted(c for b in range(16) for c in
             ((b * 4) - (2 * (b % 2)) + o for o in (0, 1, 4, 5))), list(range(64)))

print("sensor conversions (fwElmbPSU.postInstall formulas)")
uv = elmb.read_ai_uv(0)
check("CAN voltage from 120000 uV", round(uv / 1e6 * 100.0, 3), 12.0)
uv = elmb.read_ai_uv(4)
check("CAN current from 2502500 uV", round((uv / 1e6 - 2.5) * 5.0 / 0.625, 4), 0.02)

print("branch <-> slot/position labels")
check("branch 0", t.branch_label(0), "branch  0 (slot 0, position A)")
check("branch 1", t.branch_label(1), "branch  1 (slot 0, position B)")
check("branch 14", t.branch_label(14), "branch 14 (slot 7, position A)")
check("branch 15", t.branch_label(15), "branch 15 (slot 7, position B)")

print("branch spec parsing")
check("'all'", t._parse_branches("all"), list(range(16)))
check("'0,2,4'", t._parse_branches("0,2,4"), [0, 2, 4])
check("'0-3'", t._parse_branches("0-3"), [0, 1, 2, 3])

print("slot occupancy verdicts (tests/crate_scan.py)")
try:
    import argparse, os, random
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    import crate_scan as cs
    from elmbpsu_opcua import AiSample, branch_channels
except (ImportError, SystemExit) as exc:
    # crate_scan.py sys.exit()s on a missing asyncua rather than letting the
    # ImportError out, so SystemExit has to be caught here too.
    print(f"  SKIP  needs asyncua ({exc})")
else:
    VCH = set(c for b in range(16) for k, c in branch_channels(b).items()
              if k in ("canv", "adv"))

    def build(chan, state, noise, rng):
        """One 64-channel scan. Every channel not named in `chan` is an empty
        slot's: a current input floats near 0.02 V at the ADC pin, a voltage
        input sits on its 100:1 divider to ground and reads ~0.015 V of rail."""
        ch = [AiSample(c, 150 if c in VCH else 20000, True, 1.0)
              for c in range(64)]
        for (b, key), fn in chan.items():
            c = branch_channels(b)[key]
            v = fn(state)
            raw = v / 100.0 * 1e6 if key in ("canv", "adv") else v * 1e6
            raw += noise.get((b, key), 0.0) * rng.uniform(-1e6, 1e6)
            ch[c] = AiSample(c, int(raw), True, 1.0)
        return ch

    def occupancy(chan, noise=None, samples=5, seed=3):
        """The verdict tests/crate_scan.py reaches for slot 0."""
        rng, noise = random.Random(seed), noise or {}
        args = argparse.Namespace(
            v_nominal=12.0, v_tol=0.9, v_off_max=0.5, i_zero_tol=0.1,
            v_stdev_max=0.03, i_stdev_max=0.03, invert=False)
        args.v_on_min = args.v_nominal - args.v_tol
        reps = [build(chan, "on", noise, rng) for _ in range(samples)]
        data = {"do_checks": [], "off": build(chan, "off", noise, rng),
                "on": build(chan, "on", noise, rng), "repeats": reps,
                "word_on_state": 0xFFFF, "word_repeats": 0xFFFF,
                "moving": {"off": [], "on": []}}
        res = cs.analyse(data, cs.reduce_samples(reps, args), args)
        return res["slots"][0]["verdict"]

    ZERO = lambda st: 2.5                            # transducer at its zero
    FLOAT = lambda st: 0.20                          # undriven sense line
    RAIL = lambda st: 12.0 if st == "on" else 0.008  # a rail that switches
    DEAD = lambda st: 0.01                           # a rail that never rises

    def slot(cani=ZERO, adi=ZERO, cani_b=ZERO, adi_b=ZERO, rail=RAIL):
        return {(0, "cani"): cani, (0, "adi"): adi, (1, "cani"): cani_b,
                (1, "adi"): adi_b, (0, "canv"): rail, (0, "adv"): rail,
                (1, "canv"): rail, (1, "adv"): rail}

    # The regression: an EMPTY slot whose other three current inputs float at
    # 0.2 V, with a fourth drifting through the transducer's 2.5 V band. Read
    # as a module until 2026-08-27, faults and all.
    empty_but_drifting = slot(cani=lambda st: 2.44, adi=FLOAT, cani_b=FLOAT,
                              adi_b=FLOAT, rail=DEAD)
    check("empty slot, one input drifting through the 2.5 V zero",
          occupancy(empty_but_drifting, noise={(0, "cani"): 0.06}), "ABSENT")
    check("same, but that input happens to sit still this run",
          occupancy(empty_but_drifting), "ABSENT")
    check("plain empty slot", occupancy({}), "ABSENT")
    check("healthy module", occupancy(slot()), "POPULATED")
    check("module with one failed transducer, rails up",
          occupancy(slot(adi_b=FLOAT)), "POPULATED*")
    check("module with three failed transducers, rails up",
          occupancy(slot(adi=FLOAT, cani_b=FLOAT, adi_b=lambda st: 3.30)),
          "POPULATED*")
    check("module, sensors alive, no rail comes up (dead converter)",
          occupancy(slot(rail=DEAD)), "POPULATED*")
    check("module, two sensors alive, dead converter",
          occupancy(slot(cani_b=FLOAT, adi_b=FLOAT, rail=DEAD)), "POPULATED*")
    check("module drawing real load current",
          occupancy(slot(**dict((k, lambda st: 2.5 if st == "off" else 2.75)
                                for k in ("cani", "adi", "cani_b", "adi_b")))),
          "POPULATED")
    check("one sample only: no steadiness evidence, nothing discounted",
          occupancy(slot(rail=DEAD), samples=1), "POPULATED*")


# ---------------------------------------------------------------------------
# Generic ELMB tools: lib/elmb_tools.py (elmb-probe) and lib/elmb_config.py
# ---------------------------------------------------------------------------
import os, random
import elmb_tools as et
import elmb_config as ec

LAB_TEMP_1 = ("1/(1.129241e-3 + 2.341077e-4*log(1.e-6*bus1.elmb1.TPDO3.ch0.value*1000000/"
              "(2.5-1.e-6*bus1.elmb1.TPDO3.ch0.value))+8.775468e-8*pow(log(1000000*1.e-6*"
              "bus1.elmb1.TPDO3.ch0.value/(2.5-1.e-6*bus1.elmb1.TPDO3.ch0.value)),3))-273.15")

print("identity and firmware (lab requires MA44 / 0006)")
check("ascii32 firmware", et.ascii32(875839821), "MA44")
check("ascii32 minor", et.ascii32(909127728), "0006")
check("ascii32 serial (node 30 on 2026-12-17)", et.ascii32(825372741), "E021")
mk = lambda sw, minor: {"swVersion": sw, "swMinorVersion": minor,
                        "firmware": et.ascii32(sw) + "." + et.ascii32(minor),
                        "swMinorVersionText": et.ascii32(minor)}
check("MA44.0006 matches", et.firmware_check(mk(875839821, 909127728))[0], "ok")
check("MA44.0005 is older", et.firmware_check(mk(875839821, 892350512))[0], "older")
check("MA43.0003 (PSU ELMB) is another family", et.firmware_check(mk(859062605, 858796080))[0], "family")

print("NTC conversion (lab Steinhart-Hart, 1 Mohm from 2.5 V)")
check("28778 uV -> 21.56 degC (node 34, ch0, 2026-12-17)", round(et.ntc_temperature_c(28778), 2), 21.56)
check("10 kohm NTC reads ~24.75 mV", round(et.ntc_expected_uv(10000) / 1000, 2), 24.75)
check("10 kohm is 25.0 degC", round(et.ntc_temperature_c(et.ntc_expected_uv(10000)), 1), 25.0)
check("0 uV is not a thermistor", et.ntc_temperature_c(0), None)
check("above Vref is not a thermistor", et.ntc_temperature_c(2600000), None)
check("1 kohm series resistor, 11.5 kohm NTC -> same temperature",
      round(et.ntc_temperature_c(et.ntc_expected_uv(11500, 1000), 1000), 2),
      round(et.ntc_temperature_c(et.ntc_expected_uv(11500)), 2))

print("emergency frames and ADC flags")
em = et.decode_emcy(bytes.fromhex("0050900100000080"))
check("0x5000 + 0x01 is an analog-input fault", (em["code"], "analog-input" in em["text"]), (0x5000, True))
check("emergency register", em["register"], 0x90)
check("flag 9 is fine", et.adc_flag_text(9), "ok")
check("flag 137 is invalid", et.adc_flag_text(137).startswith("INVALID"), True)

print("channel specs and configuration checks")
check("'0-3'", et.parse_channels("0-3"), [0, 1, 2, 3])
check("'0-1,5,8-9'", et.parse_channels("0-1,5,8-9"), [0, 1, 5, 8, 9])
check("'all'", len(et.parse_channels("all")), 64)
try:
    et.parse_channels("60-70"); got = "accepted"
except ValueError:
    got = "rejected"
check("channel beyond 63 rejected", got, "rejected")
good = {"aiTransmissionType": 1, "channelMax": 64, "tpdo3CobId": 0x380 + 34, "tpdo3Mapped": 2}
check("good SYNC config has no problems", et.adc_config_problems(good, 34), [])
check("event-driven TPDO3 flagged", len(et.adc_config_problems(dict(good, aiTransmissionType=255), 34)), 1)
check("wrong TPDO3 COB-ID flagged", len(et.adc_config_problems(dict(good, tpdo3CobId=0x391), 34)), 1)
check("disabled TPDO3 flagged", len(et.adc_config_problems(dict(good, tpdo3CobId=0x80000000 | 0x3A2), 34)), 1)

class FakeTpdoBus:
    """An ELMB for the read-out path. `kind`: ntc (ch0-3 at 28 mV, the rest
    floating), pinned (ch0-3 held near 0 V: no excitation), adcfault (sends
    emergency frames and no TPDO3), split (40/24 frames alternately)."""
    def __init__(self, node, kind, interrupt_on_recv=None):
        self.node, self.kind, self.q, self.nmt, self.n = node, kind, [], [], 0
        self.rng = random.Random(7); self.sweep = 0; self.pending = None
        self.interrupt_on_recv = interrupt_on_recv
    def send(self, cob, data=b"", rtr=False):
        if cob == t.NMT_COB:
            self.nmt.append(data[0]); return
        if cob == t.NMT_ERR_BASE + self.node and rtr:
            self.pending = (cob, bytes([0xFF if self.nmt and self.nmt[-1] == t.NMT_PREOP else 0x05]))
            return
        if cob == t.SYNC_COB:
            self.sweep += 1
            if self.kind == "adcfault":
                self.q += [(t.EMCY_BASE + self.node, bytes.fromhex("0050900100000080"), False)] * 2
                return
            chans = range(64)
            if self.kind == "split":
                chans = range(0, 40) if self.sweep % 2 else range(40, 64)
            for ch in chans:
                if ch < 4:
                    v = {"ntc": 28700 + self.rng.randint(-40, 40), "pinned": 152}.get(self.kind, 152)
                else:
                    v = 3000 + self.sweep * 2000 + self.rng.randint(-1500, 1500)
                self.q.append((t.TPDO3_BASE + self.node, bytes([ch, 9]) + struct.pack("<i", v), False))
            self.q.append((t.TPDO1_BASE + self.node, b"\xff\x00\x00", False))
    def recv(self, deadline):
        self.n += 1
        if self.interrupt_on_recv and self.n >= self.interrupt_on_recv:
            self.interrupt_on_recv = None
            raise KeyboardInterrupt
        return self.q.pop(0) if self.q else None
    def wait_for(self, cob, timeout):
        p, self.pending = self.pending, None
        return p[1] if p and p[0] == cob else None

def run_acq(kind, **kw):
    fb = FakeTpdoBus(34, kind, kw.pop("interrupt_on_recv", None))
    return fb, et.acquire_tpdo3(fb, 34, rounds=kw.pop("rounds", 4), gap=0.01, settle=0.0, **kw)

print("TPDO3 read-out against a simulated ELMB")
fb, acq = run_acq("ntc")
st = et.channel_stats(acq)
check("healthy: 64 frames every sweep", acq.frames_per_round, [64, 64, 64, 64])
check("healthy: ch0-3 steady, others floating",
      ([st[c]["state"] for c in range(4)], set(s["state"] for s in st[4:])),
      (["steady"] * 4, {"floating"}))
check("healthy: verdict ok", et.judge_sensors(st, [0, 1, 2, 3])[0], "ok")
check("healthy: ch0 reads 21-22 degC", 21.0 < et.ntc_temperature_c(st[0]["mean_uv"]) < 23.0, True)
check("node started, then put back to PRE-OPERATIONAL", (fb.nmt, acq.final_state), ([t.NMT_START, t.NMT_PREOP], 127))
check("TPDO1 seen", acq.tpdo1, {"ff0000"})
fb, acq = run_acq("pinned")
check("no excitation: verdict pinned-low", et.judge_sensors(et.channel_stats(acq), [0, 1, 2, 3])[0], "pinned-low")
fb, acq = run_acq("adcfault")
check("ADC fault: no TPDO3, emergencies decoded", (acq.frames_per_round, len(acq.emcy), "analog" in acq.emcy[0]["text"]),
      ([0, 0, 0, 0], 8, True))
check("ADC fault: verdict no-data", et.judge_sensors(et.channel_stats(acq), [0, 1, 2, 3])[0], "no-data")
fb, acq = run_acq("split")
check("short SYNC gap: sweeps arrive split 40/24", acq.frames_per_round, [40, 24, 40, 24])
fb, acq = run_acq("ntc", interrupt_on_recv=40)
check("Ctrl-C mid-run still restores PRE-OPERATIONAL", (acq.interrupted, fb.nmt[-1], acq.final_state),
      (True, t.NMT_PREOP, 127))
check("sensors wired to channels the node does not deliver -> floating",
      et.judge_sensors(et.channel_stats(run_acq("ntc")[1]), [10, 11])[0], "floating")

print("another master on the bus, and protected ports")
srv = [{"pid": 11, "config": "/x/a.xml", "ports": ["can9"]},
       {"pid": 12, "config": "/x/b.xml", "ports": ["can13", "can15"]},
       {"pid": 13, "config": "rel.xml", "ports": None}]
c, u = et.servers_on("can13", srv)
check("server on can13 found, unreadable one reported as unknown", ([x["pid"] for x in c], [x["pid"] for x in u]), ([12], [13]))
check("free port has no conflict", et.servers_on("can8", srv)[0], [])
check("lab monitor without --config_file uses its known config",
      et.default_config_for("./labTempMonitor"), "/opt/labTempMonitor/bin/config.xml")
check("other server without --config_file: config.xml beside the binary",
      et.default_config_for("/opt/CanOpenOpcUa/bin/CanOpenOpcUa"), "/opt/CanOpenOpcUa/bin/config.xml")
check("relative binary of an unknown name: cannot tell", et.default_config_for("./other"), None)
import io
try:
    et.require_no_master("can13", servers=srv, out=io.StringIO()); got = "allowed"
except SystemExit:
    got = "refused"
check("require_no_master refuses a conflicting port", got, "refused")
try:
    et.require_no_master("can13", force=True, servers=srv, out=io.StringIO()); got = "allowed"
except SystemExit:
    got = "refused"
check("--force overrides it", got, "allowed")
os.environ.pop("CAN_PSU_PROTECTED", None)
for name, want in (("can9", "refused"), ("9", "refused"), ("can13", "allowed")):
    try:
        t.refuse_if_protected(name); got = "allowed"
    except SystemExit:
        got = "refused"
    check("protected port guard: %s" % name, got, want)
try:
    t.CanBus("can9"); got = "opened"
except SystemExit:
    got = "refused"
check("CanBus itself refuses can9", got, "refused")
os.environ["CAN_PSU_PROTECTED"] = "can4"
try:
    t.refuse_if_protected("can4"); got = "allowed"
except SystemExit:
    got = "refused"
check("CAN_PSU_PROTECTED overrides the list", got, "refused")
os.environ.pop("CAN_PSU_PROTECTED")

print("config generator (lib/elmb_config.py)")
BASE = """<?xml version="1.0" encoding="ASCII"?>
<!-- header comment that must survive -->
<configuration xmlns="http://cern.ch/quasar/Configuration">
  <Bus name="psuCtrlBus" provider="sock" port="can13" settings="125k"
       syncIntervalMs="10000" nodeGuardIntervalMs="10000">
    <Node name="psuCrate1" id="57" requestedState="OPERATIONAL" stateInfoSource="NodeGuard">
      <SdoVariable index="1009" subIndex="0" access="R" dataType="UInt32" name="hwVersion"/>
    </Node>
  </Bus>
</configuration>
"""
check("calculated variable text identical to the lab's LAB_TEMP_1",
      ec.calc_formula("bus1", "elmb1", 0, 1e6, 2.5), LAB_TEMP_1)
new = ec.add_temp(BASE, "tempElmb", 34, [0, 1, 2, 3])
sm = ec.summary(new)
check("node added on the existing bus", [(n["name"], n["id"]) for n in sm["buses"][0]["nodes"]],
      [("psuCrate1", 57), ("tempElmb", 34)])
check("four calculated variables", sm["calc"], ["TEMP_1", "TEMP_2", "TEMP_3", "TEMP_4"])
check("comments survive", "header comment that must survive" in new, True)
check("TPDO3 model present for the new node", new.count('transportMechanism="sync"'), 1)
check("replace is idempotent", ec.add_temp(new, "tempElmb", 34, [0, 1, 2, 3], replace=True), new)
check("replace can change the id", [n["id"] for n in ec.summary(ec.add_temp(new, "tempElmb", 17, [0, 1, 2, 3], replace=True))["buses"][0]["nodes"]], [57, 17])
for label, fn in (("duplicate node id rejected", lambda: ec.add_temp(BASE, "x", 57, [0])),
                  ("existing node name rejected", lambda: ec.add_temp(new, "tempElmb", 40, [0])),
                  ("unknown bus without --port rejected", lambda: ec.add_temp(BASE, "x", 40, [0], bus="nope")),
                  ("set-id onto a taken id rejected", lambda: ec.set_id(new, "tempElmb", 57)),
                  ("set-id on an unknown node rejected", lambda: ec.set_id(new, "ghost", 5))):
    try:
        fn(); got = "accepted"
    except ec.ConfigError:
        got = "rejected"
    check(label, got, "rejected")
check("set-id changes only that node", [(n["name"], n["id"]) for n in ec.summary(ec.set_id(new, "tempElmb", 17))["buses"][0]["nodes"]],
      [("psuCrate1", 57), ("tempElmb", 17)])
two = ec.add_temp(BASE, "tempElmb", 34, [0, 1, 2, 3], bus="tempBus", port="can15")
check("new bus on another port", [(b["name"], b["port"], [n["id"] for n in b["nodes"]]) for b in ec.summary(two)["buses"]],
      [("psuCtrlBus", "can13", [57]), ("tempBus", "can15", [34])])
check("set-port moves a bus", [b["port"] for b in ec.summary(ec.set_port(two, "tempBus", "can13"))["buses"]], ["can13", "can13"])
one_ohm = ec.add_temp(BASE, "tempElmb", 34, [0], series_ohm=1000)
check("series resistor lands in the formula", "*1000/(2.5-" in one_ohm and "*1000000/(2.5-" not in one_ohm, True)

# ---------------------------------------------------------------------------
# Temperature sensor map, monitor and config sync: lib/elmbpsu_temp.py
# ---------------------------------------------------------------------------
import datetime as _dt, json as _json, tempfile, threading, time as _time
import elmbpsu_temp as tm_

def _sensors(**kw):
    return ('<temperatureSensors version="1"><elmb bus="psuCtrlBus" node="tempElmb"/><ntc/>%s'
            '</temperatureSensors>' % kw.get("body", ""))

SM_XML = _sensors(body='<sensor name="TEMP_1" channel="0" label="inlet" location="rear" warn="40" alarm="50"/>'
                       '<sensor name="TEMP_2" channel="1" label="outlet"/>')

print("sensor map parsing and validation")
smap = tm_.parse_sensors(SM_XML)
check("sensors, labels and limits", [(s.name, s.channel, s.label, s.warn, s.alarm) for s in smap.sensors],
      [("TEMP_1", 0, "inlet", 40.0, 50.0), ("TEMP_2", 1, "outlet", None, None)])
check("label defaults to the name when absent", tm_.parse_sensors(_sensors(body='<sensor name="A" channel="0"/>')).sensors[0].label, "A")
for label, xml in (("duplicate name", _sensors(body='<sensor name="A" channel="0"/><sensor name="A" channel="1"/>')),
                   ("two sensors on one channel", _sensors(body='<sensor name="A" channel="0"/><sensor name="B" channel="0"/>')),
                   ("name that is not a formula token", _sensors(body='<sensor name="my sensor" channel="0"/>')),
                   ("channel out of range", _sensors(body='<sensor name="A" channel="64"/>')),
                   ("alarm below warn", _sensors(body='<sensor name="A" channel="0" warn="50" alarm="40"/>')),
                   ("no sensors", _sensors()),
                   ("no <elmb>", '<temperatureSensors><sensor name="A" channel="0"/></temperatureSensors>'),
                   ("wrong root element", '<x/>'), ("not XML", "<<")):
    try:
        tm_.parse_sensors(xml); got = "accepted"
    except tm_.SensorMapError:
        got = "rejected"
    check(label + " rejected", got, "rejected")
repo_cfg = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config")
real = tm_.load_sensors(os.path.join(repo_cfg, "temperature-sensors.xml"))
check("the shipped sensor map matches the shipped server config",
      tm_.check_against_config(real, open(os.path.join(repo_cfg, "config-elmbpsu.xml")).read()), [])

print("sensor map <-> server config (elmb-config apply-sensors)")
cfg = ec.add_temp(BASE, "tempElmb", 34, [0, 1], names=["TEMP_1", "TEMP_2"])
check("consistent after add-temp --names", tm_.check_against_config(smap, cfg), [])
renamed = tm_.parse_sensors(_sensors(body='<sensor name="RACK_IN" channel="5" label="a"/><sensor name="RACK_OUT" channel="6"/>'))
probs = tm_.check_against_config(renamed, cfg)
check("renamed map is reported against the old config", (len(probs), "RACK_IN" in probs[0]), (4, True))
wrong_ch = tm_.parse_sensors(_sensors(body='<sensor name="TEMP_1" channel="7"/><sensor name="TEMP_2" channel="1"/>'))
check("wrong channel is reported", [("another channel" in p) for p in tm_.check_against_config(wrong_ch, cfg)], [True])
cfg2 = ec.apply_sensors(cfg, renamed)
check("apply-sensors renames and remaps", ec.summary(cfg2)["calc"], ["RACK_IN", "RACK_OUT"])
check("... and reads the new channels", ("tempElmb.TPDO3.ch5.value" in cfg2, "tempElmb.TPDO3.ch0.value" in cfg2), (True, False))
check("apply-sensors is idempotent", ec.apply_sensors(cfg2, renamed), cfg2)
check("consistent after apply-sensors", tm_.check_against_config(renamed, cfg2), [])
check("the node and the header comment are untouched", ("header comment that must survive" in cfg2, cfg2.count('name="tempElmb"')), (True, 1))
for label, fn in (("apply-sensors without the node rejected", lambda: ec.apply_sensors(BASE, smap)),
                  ("a name used by an unrelated variable rejected",
                   lambda: ec.apply_sensors(cfg2.replace("</configuration>", '<CalculatedVariable name="Z" value="1"/></configuration>'),
                                            tm_.parse_sensors(_sensors(body='<sensor name="Z" channel="0"/>')))),
                  ("--names count mismatch rejected", lambda: ec.add_temp(BASE, "t", 34, [0, 1], names=["A"]))):
    try:
        fn(); got = "accepted"
    except ec.ConfigError:
        got = "rejected"
    check(label, got, "rejected")

print("temperature monitor (fake reader)")
class FakeReader:
    def __init__(self):
        self.vals = {"TEMP_1": (20.0, True), "TEMP_2": (21.0, True)}
        self.n, self.fail, self.freeze, self.closed = 0, None, False, 0
    def read(self):
        if self.fail:
            raise ConnectionError(self.fail)
        if not self.freeze:
            self.n += 1
        ts = _dt.datetime(2026, 1, 1, 0, 0, 0) + _dt.timedelta(seconds=self.n)
        return [tm_.Reading(n, v if ok else None, ok, ts) for n, (v, ok) in self.vals.items()]
    def close(self):
        self.closed += 1

T = [1000.0]
fr = FakeReader()
alarms_seen = []
mon = tm_.TempMonitor(smap, fr, clock=lambda: T[0], on_alarm=alarms_seen.append, stale_s=60)
def step(v1=None, dt_=2.0, **kw):
    if v1 is not None:
        fr.vals["TEMP_1"] = (v1, True)
    T[0] += dt_
    return mon.read_once()
step(20.0); step(21.0)
check("a row per fresh sweep", len(mon.rows), 2)
fr.freeze = True; step(); step()
check("no row while the source timestamp is unchanged", len(mon.rows), 2)
fr.freeze = False
mon.mark("branch 3 ON")
check("mark() adds a labelled row carrying the last values",
      [(ev, v.get("TEMP_1")) for _, ev, v in mon.rows][-1], ("branch 3 ON", 21.0))
st = mon.stats()["TEMP_1"]
check("stats: first/last/min/max/rise", (st["first"], st["last"], st["min"], st["max"], st["rise"], st["n"]), (20.0, 21.0, 20.0, 21.0, 1.0, 2))
step(41.0)
check("warn limit crossed once", ([a.level for a in mon.alarms], mon.warned.is_set(), mon.tripped.is_set()), (["warn"], True, False))
step(39.5); step(41.0)
check("hysteresis: still warn at 39.5, no second event", [a.level for a in mon.alarms], ["warn"])
step(38.0); step(41.0)
check("re-arms below limit minus hysteresis", [a.level for a in mon.alarms], ["warn", "warn"])
step(51.0); step(52.0)
check("alarm sets the trip flag, once", ([a.level for a in mon.alarms][2:], mon.tripped.is_set()), (["alarm"], True))
check("on_alarm callback got every event", [a.level for a in alarms_seen], ["warn", "warn", "alarm"])
check("alarm marker is logged", [ev for _, ev, _ in mon.rows if ev.startswith("ALARM")], ["ALARM TEMP_1 51.0 >= 50"])
fr.vals["TEMP_2"] = (None, False); step(30.0)
check("a Bad sensor is recorded, the other still read", (mon.latest()["TEMP_2"].ok, mon.latest()["TEMP_1"].value, "TEMP_2: Bad" in mon.errors[-1][1]), (False, 30.0, True))
fr.freeze = True; T[0] += 100; mon.read_once()
check("stale data is reported", any("no new data" in e[1] for e in mon.errors), True)
_json.dumps(mon.to_dict(), default=str)
check("to_dict is JSON-serialisable and counts marks", [m["event"] for m in mon.to_dict()["marks"]][:1], ["branch 3 ON"])
n_data = mon.stats()["TEMP_1"]["n"]
check("summary counts data samples, not marks or alarm rows", ("(%d samples)" % n_data in mon.summary_text(), n_data < len(mon.rows)), (True, True))
check("summary names the labels and the alarm", ("inlet" in mon.summary_text(), "ALARM TEMP_1" in mon.summary_text()), (True, True))

print("temperature monitor (thread, CSV, reconnect)")
fr = FakeReader()
csvp = os.path.join(tempfile.mkdtemp(), "t.csv")
mon = tm_.TempMonitor(smap, fr, period=0.05, csv_path=csvp, required=True)
mon.start(); mon.mark("hello")
_time.sleep(0.4)
fr.fail = "link down"; _time.sleep(0.3)
down = (mon.connected, mon.errors[-1][1] if mon.errors else None, fr.closed >= 1)
rows_down = len(mon.rows)
fr.fail = None; _time.sleep(0.4)
recovered = (mon.connected, len(mon.rows) > rows_down)
mon.stop()
check("a dropped link is recorded and the reader closed for reconnect", down, (False, "ConnectionError: link down", True))
check("... and the sampler recovers by itself", recovered, (True, True))
lines = open(csvp).read().splitlines()
check("CSV header and rows", (lines[0], len(lines) > 4, any(",hello," in l for l in lines)), ("time,elapsed_s,event,TEMP_1,TEMP_2", True, True))
fr = FakeReader(); fr.fail = "no server"
try:
    tm_.TempMonitor(smap, fr, required=True).start(); got = "started"
except RuntimeError:
    got = "raised"
check("required=True raises when the first read fails", got, "raised")
fr = FakeReader(); fr.fail = "no server"
quiet = tm_.TempMonitor(smap, fr, period=0.05).start(); _time.sleep(0.2); quiet.stop()
check("default never raises into the test; the problem is kept", [e[1] for e in quiet.errors], ["ConnectionError: no server"])

try:
    import asyncua  # noqa: F401
    have_ua = True
except ImportError:
    have_ua = False
print("temperature monitor against a real OPC-UA server" + ("" if have_ua else "  (SKIP: needs asyncua)"))
if have_ua:
    import asyncio, socket as _socket
    from asyncua import Server, ua
    with _socket.socket() as s_:
        s_.bind(("127.0.0.1", 0)); port = s_.getsockname()[1]
    live = {"TEMP_1": (23.5, True), "TEMP_2": (None, False)}
    up, stop_srv, err = threading.Event(), threading.Event(), []
    def serve():
        async def run():
            srv = Server()
            await srv.init()
            srv.set_endpoint("opc.tcp://127.0.0.1:%d/" % port)
            idx = await srv.register_namespace("OPCUASERVER")
            nodes = {n: await srv.nodes.objects.add_variable(ua.NodeId(n, idx), n, 0.0) for n in live}
            async with srv:
                up.set()
                while not stop_srv.is_set():
                    for n, (v, ok) in live.items():
                        dv = ua.DataValue(ua.Variant(float(v or 0.0), ua.VariantType.Double),
                                          ua.StatusCode(0 if ok else ua.StatusCodes.BadWaitingForInitialData),
                                          SourceTimestamp=_dt.datetime.utcnow())
                        await nodes[n].write_value(dv)
                    await asyncio.sleep(0.15)
        try:
            asyncio.run(run())
        except Exception as exc:
            err.append(exc); up.set()
    th = threading.Thread(target=serve, daemon=True); th.start()
    up.wait(10)
    if err:
        check("test OPC-UA server started", repr(err[0]), "ok")
    else:
        got = None
        with tm_.TempMonitor.connect("opc.tcp://127.0.0.1:%d/" % port, smap, period=0.2, required=True) as m:
            m.mark("start")
            deadline = _time.time() + 10
            while _time.time() < deadline and len(m.rows) < 4:
                _time.sleep(0.1)
            first = m.latest()
            live["TEMP_2"] = (24.25, True)
            deadline = _time.time() + 10
            while _time.time() < deadline and not m.latest()["TEMP_2"].ok:
                _time.sleep(0.1)
            second = m.latest()
        check("reads the calculated variables by name over OPC-UA", (round(first["TEMP_1"].value, 2), first["TEMP_1"].ok), (23.5, True))
        check("a Bad status comes through as Bad, not as a number", (first["TEMP_2"].ok, first["TEMP_2"].value), (False, None))
        check("... and recovers when the server delivers a value", (second["TEMP_2"].ok, round(second["TEMP_2"].value, 2)), (True, 24.25))
        check("source timestamps drive the rows", len([r for r in m.rows if not r[1]]) >= 2, True)
        stop_srv.set(); th.join(5)

print()
print(f"{'ALL TESTS PASSED' if not fails else str(len(fails)) + ' FAILURE(S): ' + ', '.join(fails)}")
sys.exit(1 if fails else 0)
