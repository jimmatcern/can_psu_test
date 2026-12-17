# Temperature ELMBs and generic ELMB bring-up

Read out NTC thermistors through an ELMB, and find out quickly which of
"sensors", "motherboard", "ELMB" or "configuration" is at fault when the numbers
are wrong. Everything here works without WinCC OA, and the first three steps
without the OPC-UA server.

Written from a bench session on 2026-12-17 (`pcaticstest08`, three different
ELMBs on one motherboard in one afternoon). The commands are the ones that
session needed; the failure signatures in §4 are what it actually produced.

| tool | does | needs |
|---|---|---|
| `elmb-probe` ([lib/elmb_tools.py](../lib/elmb_tools.py)) | find ELMBs, identify by serial, check firmware and ADC set-up, read all 64 channels, decode emergencies, convert NTC readings | stdlib only |
| `elmb-config` ([lib/elmb_config.py](../lib/elmb_config.py)) | add a temperature node and its `TEMP_n` variables to the server config, change a node id or port | stdlib only |
| `elmbpsu-server` | start/stop the OPC-UA server (works as root without `sudo`) | venv |
| `elmbpsu-temp` ([lib/elmbpsu_temp.py](../lib/elmbpsu_temp.py)) | **monitor** the temperatures through the server: sensor labels, CSV log, limits, `TempMonitor` for tests — §7 | server running; `asyncua` |

Run `source .venv/bin/activate` first. `elmb-probe ... -h` lists every option;
`--json` gives machine-readable output.

---

## 1. The circuit, and what the ADC should read

The lab's own conversion (`/opt/labTempMonitor/bin/config.xml`, `LAB_TEMP_1/2`)
assumes each NTC sits in series with **1 MΩ** from **2.5 V**, the ADC measuring
across the NTC:

```
R = 1e6 · V / (2.5 − V)                       V = ADC reading in volts
1/T = 1.129241e-3 + 2.341077e-4·ln R + 8.775468e-8·(ln R)³      T in kelvin, R in ohm
```

Those are the coefficients of a 10 kΩ NTC (25 °C at ~10 kΩ). The excitation is
only about 2.5 µA, so the voltage across the thermistor is small — **tens of
millivolts, not volts**:

| temperature | NTC | ADC reads |
|---|---|---|
| 0 °C | ~32.6 kΩ | ~79 mV |
| 22 °C | 11.5 kΩ | ~28 mV |
| 25 °C | 10 kΩ | ~25 mV |
| 40 °C | ~5.3 kΩ | ~13 mV |

Predict it before connecting anything: put a multimeter on the sensor, then

```bash
elmb-probe ntc --ohm 11500          # -> ADC should read ~28 mV, ~22 degC
elmb-probe ntc 28778 28519          # microvolts from a read-out -> ohm, degC
```

Verified on 2026-12-17: sensors that measured **11.5 kΩ** at the motherboard
read **28.2–28.8 mV** on ADC channels 0–3, i.e. **21.6–22.1 °C**. The lab
formula is right for this board **as built**; what the motherboard's 1 kΩ
resistor arrays are for was not established (a 1 kΩ *bias* from 2.5 V would have
read ~2.3 V, which is not what we saw). If your series resistor is not 1 MΩ, pass
`--series-ohm` to `elmb-probe adc` and `elmb-config add-temp`.

## 2. Procedure

```bash
# 0. the port must be UP at 125 kbit/s and not somebody else's (needs root for linkup)
./tests/can_diag.py
elmbpsu-can --iface can13 linkup          # or: sudo ip link set can13 down / type can bitrate 125000 / up

# 1. which ELMBs are there, and which physical unit is each? (id changes when you swap hardware)
elmb-probe find --ifaces can13            # node id, NMT state, firmware, SERIAL

# 2. is it set up for SYNC-driven ADC read-out, and is the firmware the lab's?
elmb-probe --iface can13 --node 34 info

# 3. read all 64 channels; say which ones carry sensors for a verdict + temperatures
elmb-probe --iface can13 --node 34 adc --expect 0-3
```

Step 3 takes `--rounds` sweeps (default 4) `--gap` seconds apart (default 12 s, one
ADC sweep) — about a minute. It NMT-starts the node, sends SYNC, collects TPDO3,
and **always puts the node back to PRE-OPERATIONAL**, also on Ctrl-C.

Then the server, so the temperatures are live OPC-UA variables:

```bash
elmb-config add-temp --node tempElmb --id 34 --channels 0-3 --note "serial B154"   # --replace to redo
elmb-config show
elmbpsu-server --log-file /tmp/server.log start --wait-ready     # as root; sudo is skipped automatically
```

`TEMP_1`..`TEMP_4` are top-level objects in the server's address space (each is
itself a Variable, not a folder). Read them with any OPC-UA client; their value is
°C and their quality is Good only while `adcFlag < 128`. To name, label and log them,
see §7.

**Moving the ELMB** to another port or id changes nothing else:
`elmb-config set-port --bus psuCtrlBus --port can15`, `elmb-config set-id --node tempElmb --id 17`,
or give the sensors their own bus: `add-temp ... --bus tempBus --port can15`.
Restart the server afterwards. Any `elmb-config` command takes `--dry-run`.

## 3. While a server runs on that port

Two CANopen masters on one bus corrupt each other's SDO transfers. The tools
therefore look at the process table first: **a CanOpenOpcUa server whose config
lists the port blocks `info`, `adc`, `sdo-read` and `sdo-write`** (`--force`
overrides), and `find` falls back to scan-only. Stop your own server with
`elmbpsu-server stop`; do not stop somebody else's. A server whose config could
not be read produces a warning, not a refusal.

`can9` — the lab temperature monitor — is a **protected port**: no tool here will
open it. Override the list with `CAN_PSU_PROTECTED="can9,..."`.

## 4. Reading the result

`elmb-probe adc` classifies every channel from its readings over the sweeps:

| state | meaning |
|---|---|
| `steady` | quiet (stdev ≤ 0.2 mV) and clearly non-zero — a driven signal; **what a working thermistor looks like** |
| `floating` | noisy and drifting — an open input picking up noise (10–100 mV, creeping a few mV per sweep) |
| `pinned-low` | quiet and within 1 mV of 0 V — held at ground |
| `invalid` | every sample carries the error flag (`adcFlag ≥ 128`; 137 = 128 + 9) |
| `no-data` | nothing arrived for the channel |

and, with `--expect`, a verdict on the channels you wired. The three outcomes met
on 2026-12-17, each on a different ELMB on the same motherboard and sensors:

| ELMB (node / serial / firmware) | what it did | verdict | meaning |
|---|---|---|---|
| **34 / B154 / MA44.0005** | ch0–3 steady at 28.2–28.8 mV, all 64 frames per sweep, no emergencies | `ok` | works: 21.6–22.1 °C |
| **30 / E021 / MA44.0005** | ch0–3 pinned at 0.15 mV and very quiet (~13 nA through 11.5 kΩ); everything else floating; **no emergency, flags normal** | `pinned-low` | **silent fault**: converts fine but no excitation reaches the sensors. Seen again after a power-supply change; with the sensors removed the same channels floated like the rest |
| **17 / B349 / MA44.0006** | **no TPDO3 at all**; two emergency frames per SYNC `00 50 90 01 00 00 00 80` | `no-data` | **ADC fault**: error code 0x5000, first manufacturer byte 0x01 = analog-input fault (fwElmb invalidates the AI channels). Suspect the ELMB's analog supply or ADC |

Other signatures:

| you see | usually |
|---|---|
| ch0–3 `floating` like everything else | sensors not connected, or on other channels |
| `adc` prints a PROBLEM line from `info` | TPDO3 not SYNC-driven (`aiTransmissionType` ≠ 1), COB-ID mismatch, nothing mapped — fix the ELMB or the model |
| frames per sweep alternate 40 / 24 | `--gap` shorter than one ADC sweep |
| `find` shows the node, then reads fail | another master is active, or the node is mid-reset |
| a node id you did not expect | a different ELMB — compare the **serial** |

**Telling a faulty ELMB from a faulty motherboard:** swap only the ELMB module and
repeat. 30 and 34 had identical firmware and identical ADC/TPDO3 registers
(range 4, mode 1, rate 0, SYNC), so the difference was in the hardware; swapping
it back to 30 on the same board is what tells *module defect* from *bad
connector contact*. Label modules by serial — the node id will not tell you.

## 5. Lessons learned

1. **Scan, never assume the node id.** It changed with each ELMB (30 → 17 → 34),
   and the tools default to none. `elmb-probe find` lists id **and serial**; the
   serial is the physical unit.
2. **A link does not stay up.** `can13`, raised on 2026-12-09, was DOWN again on 2026-12-17,
   and a port nobody raised is DOWN too. `find` says so and names the root command;
   bringing a port up needs root.
3. **Never run a second master.** Scan and dump only while a server runs (§3).
4. **Put the node back.** A read that is killed after NMT start leaves the ELMB
   OPERATIONAL. `acquire_tpdo3()` restores PRE-OPERATIONAL in a `finally` and on
   SIGTERM; the CLI reports the final state.
5. **SYNC no faster than one ADC sweep (~12 s).** At 4 s the 64 channels arrived
   as alternating 40- and 24-frame bursts, and consecutive values were largely the
   same conversion read twice ([REFERENCE.md](REFERENCE.md) §6, "How long one sweep takes").
6. **Do not trust on-request reads (SDO 0x2404) for temperatures.** On the
   temperature ELMB they gave identical values on several channels and 5.6 V on
   an open one; through the server they return `Bad` on the PSU ELMB. TPDO3 is
   the path the lab uses.
7. **An open input is not zero.** It floats at 10–100 mV and drifts. A reading of
   "a few tens of mV" does not prove a sensor; its **stability** does. That is why
   the verdict uses stdev, and why a sensor held at 0 V is the *abnormal* case.
8. **No emergency does not mean no fault.** Node 30 was faulty without sending one;
   node 17 sent two per SYNC and no data. Read both the data and the emergencies.
9. **Firmware is not what separated working from non-working.** The lab requires
   MA44.**0006** (the lost-RTR node-guard fix); of three ELMBs the only 0006 was the
   one with the ADC fault, and the two .0005 units included the working one. Still
   worth upgrading; `elmb-probe info` reports it and `find` tags it `lab-fw`.
10. **The wrappers assumed an interactive `sudo`.** `elmbpsu-server`,
    `elmbpsu-smoketest` and `elmbpsu-cratescan` ran everything under `sudo`,
    which cannot prompt in a non-interactive shell. They now skip `sudo` when
    already root, and detach the server fully. Run them as root (for example
    `icsrun --root`, or `sudo -E` in your own terminal) with
    `PYTHONDONTWRITEBYTECODE=1` so root does not leave `__pycache__` in the repo.
    The server is found by `pgrep -f "^/opt/.../CanOpenOpcUa .*<config>"`, so
    **start it with the absolute binary path**. Its log **appends** across runs:
    read the *last* node table to see which ids it actually has.
11. **Measure before blaming.** Sensor resistance at the motherboard (11.5 kΩ)
    ruled out wiring and sensors in one reading and predicted the 28 mV that a
    good ELMB then produced — keep a multimeter on the bench and use
    `elmb-probe ntc --ohm`.

## 6. From Python

```python
from elmbpsu_can import CanBus, Elmb, scan_bus
from elmb_tools import (identify, firmware_check, read_adc_config, acquire_tpdo3,
                        channel_stats, judge_sensors, ntc_temperature_c)

bus = CanBus("can13")                      # refuses protected ports
print(scan_bus(bus))                       # [(34, 127), (57, 5)]
acq = acquire_tpdo3(bus, 34, rounds=3)     # NMT start, SYNC x3, back to PRE-OP
st = channel_stats(acq)
print(judge_sensors(st, [0, 1, 2, 3]))     # ('ok', 'sensor channels are steady ...')
print([round(ntc_temperature_c(st[c]["mean_uv"]), 2) for c in range(4)])
```

`tests/selftest.py` exercises all of it against simulated ELMBs — healthy, no
excitation, ADC fault, split sweeps, Ctrl-C — so the tools can be checked
without hardware.


---

## 7. Monitoring temperatures during a test

The server (not `elmb-probe`) is the right reader once the ELMB is configured: it
shares the bus with the PSU crate, so a test can log temperatures while it switches
branches without a second CANopen master, and the same session can serve both.
`elmb-probe adc` is for bring-up and fault-finding, with the server stopped.

```
 temperature-sensors.xml ──elmb-config apply-sensors──▶ config-elmbpsu.xml ──▶ CanOpenOpcUa ──▶ TEMP_1..4 (OPC-UA)
   names, channels, labels,                               (calculated variables)                       │
   locations, warn/alarm limits ────────────────────────────────────────────────▶ elmbpsu_temp.py ◀────┘
```

### Labels: what the server can and cannot carry

`CalculatedVariable` has three attributes — `name`, `value`, `status` — and nothing
else; the published variables have no Description either (reading it returns
`BadAttributeIdInvalid`). So the **name is the only label the server config
supports**: it is the OPC-UA node id (`ns=2;s=<name>`), so a client sees
`RACK_INLET` instead of `TEMP_1` if you rename it. Anything richer — a label, a
location, limits — lives in the sensor map
[config/temperature-sensors.xml](../config/temperature-sensors.xml), which
`elmbpsu_temp` joins to the live values by name:

```xml
<temperatureSensors version="1">
  <elmb bus="psuCtrlBus" node="tempElmb" serial="B154"/>     <!-- names from config-elmbpsu.xml -->
  <ntc seriesOhm="1000000" vref="2.5"/>
  <sensor name="TEMP_1" channel="0" label="NTC 1" location="" warn="45" alarm="60"/>
  ...
```

A name must be letters, digits and `_` (it is also a formula token); channels and names
are unique. The shipped labels are **placeholders** — nobody has written down where
the four NTCs are mounted. After editing the map:

```bash
elmb-config apply-sensors --dry-run     # shows the diff of config-elmbpsu.xml
elmb-config apply-sensors               # then restart the server if a NAME or CHANNEL changed
elmbpsu-temp sensors                    # lists the map and says whether it matches the server config
```

`apply-sensors` rewrites only the calculated variables of that ELMB (the lab's formula,
the map's names/channels/circuit) and is idempotent. A label, location or limit change
needs no server restart — the server never sees them.

### The command line

```bash
elmbpsu-temp read                  # one reading of every sensor; exit 1 if any is Bad or past its alarm limit
elmbpsu-temp log --csv run.csv     # sample until Ctrl-C (or --duration S), print changes, CSV, summary
```

Both talk to `opc.tcp://<hostname>:48012` (`--endpoint`). `log` prints a row when the ELMB
delivers a fresh sweep, which is every `syncIntervalMs` (10 s here) — sampling faster
only repeats the cache.

### Next to a test (the library)

```python
from elmbpsu_temp import TempMonitor

with TempMonitor.connect(endpoint, csv_path="run.csv") as tm:   # sensors: config/temperature-sensors.xml
    tm.mark("all branches ON")          # a labelled row in the CSV, to correlate with test steps
    switch_everything_on()
    ...
    if tm.tripped.is_set():             # an ALARM limit was crossed: stop the test
        abort()
print(tm.summary_text())                # first / last / min / max / rise per sensor, alarms, problems
report["temperatures"] = tm.to_dict()   # JSON-friendly: stats, alarms, marks, errors
```

| | |
|---|---|
| `TempMonitor.connect(endpoint, sensors=None, client=None, required=False, period=2, csv_path=None, on_alarm=None)` | starts a background sampler; `client=` reuses a connected asyncua sync `Client` |
| `tm.mark(text)` | labelled row, carrying the last values |
| `tm.latest()` | `{name: Reading(name, value, ok, ts)}`; `value` is degC, `None` when Bad |
| `tm.tripped` / `tm.warned` | `threading.Event`s set when an alarm / warn limit is first crossed (re-armed 1 °C below it) |
| `tm.stats()`, `tm.summary_text()`, `tm.to_dict()` | for the report |
| `tm.errors` | `[(time, text)]`: Bad sensor, server unreachable, no new data for 60 s |

The monitor never raises into the test: an unreachable server or a Bad sensor lands
in `tm.errors` and the sampler keeps retrying (reconnecting on its own). Pass
`required=True` to raise at start instead, if a test must not run blind.

### A live page and a CSV, in the background

`elmbpsu-web` (or `./elmbpsu-web.sh start|stop|status|log`) serves a plot of the sensors, by
their map labels, and saves every sweep to `data/temps-<time>.csv`. How to start it, rename a
sensor so the page keeps working, and what the messages mean when it shows nothing: the
README, section 8 ("Procedure" and "Troubleshooting" under *Monitoring the temperatures*).

### With the crate scan

```bash
elmbpsu-cratescan --use-running-server --temps --temp-csv scan_temps.csv --json scan.json
```

`--temps` starts a monitor on the same server, marks each step (`as found`, `all
branches OFF`, `all branches ON`, `repeat scans`, `end of scan`), prints the summary
after the report and stores it under `temperatures` in `--json`. An **alarm** limit
counts as a fault (exit 1); no temperature at all counts as "could not judge" (exit 2).
`--temp-sensors FILE` and `--temp-period S` select another map and rate.

### Limits of this

- Only the server path: `elmb-probe adc` needs the bus to itself, so it cannot run
  alongside a monitor. Direct CAN reads for a temperature log would mean a second
  master — do not.
- Source timestamps are per channel (the ELMB sends one frame per channel, ~90 ms
  apart), so a poll can land between two channels of one sweep and log a row with
  partly old values. `stats()` is not distorted, but `samples` counts rows, not sweeps.
- With `syncIntervalMs` 10 s, one ADC sweep (~12 s) is longer than the SYNC gap.
  For slow temperature drift this does not matter; do not read it as a 10 s time resolution.
- Warn/alarm limits (45/60 °C) are generic placeholders, not derived from the PSU's
  specification. Set them per location.
