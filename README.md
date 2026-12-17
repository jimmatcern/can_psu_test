# ELMB PSU crate — bring-up and control without WinCC OA

Test and operate a CERN ELMB PSU crate over CANopen, either straight over
SocketCAN or through the CERN CanOpenOpcUa server — replacing WinCC OA +
fwElmbPSU + fwElmb, none of which is installed here.

Reverse-engineered from `ElmbPsuIntroduction.pdf`, `fwElmbPSU/`, `fwElmb/` and
`CanOpenOpcUa/`, then verified against a real crate on 2026-08-25.

| | |
|---|---|
| **Start here** | [docs/QUICKSTART.md](docs/QUICKSTART.md) — the operator procedure |
| **Protocol, mappings, server behaviour** | [docs/REFERENCE.md](docs/REFERENCE.md) |
| **This crate, this machine, what is open** | [docs/HANDOFF.md](docs/HANDOFF.md) |
| **Which parameters to change** | [config/README.md](config/README.md) |
| **Temperature ELMBs; find and check any ELMB; monitor temperatures during a test** | [docs/TEMPERATURE.md](docs/TEMPERATURE.md) — §8 below is the short version |

## Layout

```
setup.sh                  restores the workspace: reference repos, venv, checks
config/                   the two CanOpenOpcUa XML files + what to change in them
lib/elmbpsu_can.py        SocketCAN control/diagnosis tool, zero dependencies
lib/elmbpsu_opcua.py      OPC-UA client — the fwElmbPSU replacement
lib/elmbpsu_server.py     start/stop the CanOpenOpcUa server itself
lib/elmb_tools.py         any ELMB: find, identify by serial, check firmware and ADC set-up,
                          read all 64 channels, decode emergencies, NTC temperatures
lib/elmb_config.py        add / move a temperature ELMB node in the server config; apply the sensor map
lib/elmbpsu_temp.py       temperature monitor: sensor map, TempMonitor for tests, elmbpsu-temp CLI
tests/can_diag.py         read-only pre-flight: OPC-UA servers, CAN ports, who owns what
tests/selftest.py         offline verification against simulated ELMBs and a test OPC-UA server, 146 checks
tests/smoke_test.py       start server, scan bus, ping, stop server
tests/crate_scan.py       full sweep: occupancy, switching, sensor health
docs/                     QUICKSTART, REFERENCE, HANDOFF, TEMPERATURE
```

`CanOpenOpcUa/`, `fwElmb/` and `fwElmbPSU/` appear at the root after setup —
read-only reference, gitignored, never imported.

## 1. Setup

```bash
git clone https://github.com/jimmat92/can_psu_test.git
cd can_psu_test
./setup.sh                 # --ssh if you have a CERN GitLab SSH key;
                           # over HTTPS, use a personal access token as the password
source .venv/bin/activate
```

`setup.sh` clones the pinned reference repos, builds `.venv` (asyncua, `lib/` on
the import path, `CAN_PSU_TEST`/`CAN_PSU_CONFIG` exported), and verifies the
workspace. Activating the venv puts the tools on `PATH`:

| command | is | command | is |
|---|---|---|---|
| `can-diag` | `tests/can_diag.py` | `elmbpsu-server` | `lib/elmbpsu_server.py` |
| `elmbpsu-can` | `lib/elmbpsu_can.py` | `elmbpsu-selftest` | `tests/selftest.py` |
| `elmbpsu-opcua` | `lib/elmbpsu_opcua.py` | `elmbpsu-smoketest` | `tests/smoke_test.py` |
| | | `elmbpsu-cratescan` | `tests/crate_scan.py` |
| `elmb-probe` | `lib/elmb_tools.py` | `elmb-config` | `lib/elmb_config.py` |
| `elmbpsu-temp` | `lib/elmbpsu_temp.py` | | |

`can_diag.py`, `elmbpsu_can.py`, `elmb_tools.py`, `elmb_config.py` and `elmbpsu_temp.py` are
stdlib-only (`elmbpsu_temp` imports `asyncua` when it connects) and also run by path with no venv. Everything else needs `asyncua` or imports `lib/` by name.

Flags: `--check` verifies without building, `--no-venv` skips the venv,
`--dest ..` puts the reference repos beside the repo, `--submodules` inits
CanModuleMain/LogIt if you intend to build the server.

## 2. Check the machine before you touch anything

`pcaticstest08` is **shared**, and a bus that already carries a CANopen master
is not yours to take. Run this first — read-only, configures no link, transmits
no frame:

```bash
./tests/can_diag.py          # --json for machine-readable, --no-probe to skip connecting
```

It reports OPC-UA servers running here (each listening port gets an OPC-UA
`HELLO` per OPC 10000-6 §7.1.2 — `ACK` or `ERR` proves a server — then
`GetEndpoints` for its application name, so you see *which* server it is), every
CAN interface with link/CAN state, bitrate and live frame rate, and which are
free. "Used" comes from the kernel's own receive lists
(`/proc/net/can/rcvlist_*`), so it covers every user on the box whether or not
you can read their `/proc`.

This host has four **SysTec Multiport CAN-to-USB** boxes, `can8`…`can15`.
**`can9` runs a production lab temperature monitor — never touch it.** The crate
is on `can13`. Do not assume that is still true; that is what the script is for.

As a backstop, **every tool in this repo refuses to open or reconfigure a protected
port** (`can9` by default; `CAN_PSU_PROTECTED="can9,..."` changes the list), so a
mistyped `--iface` cannot make you a second master on the lab's bus. A port can also
come back **DOWN** between sessions — check `ip -br link` rather than assuming.

Bring a free port up at the ELMB PSU default bitrate:

```bash
sudo ip link set can13 down
sudo ip link set can13 type can bitrate 125000
sudo ip link set can13 up
```

**The control bus has no built-in terminators** — fit 120 Ω at both ends
yourself. DE-9 (CiA-303): pin 2 = CAN-L, 3 = CAN GND, 7 = CAN-H, 9 = optional V+.

## 3. Fastest path: talk to the ELMB directly

`lib/elmbpsu_can.py` speaks CANopen straight over SocketCAN using CPython's
built-in `AF_CAN` — nothing to build or install. Use it to answer "is the crate
alive and can I switch a branch?" before investing in the OPC-UA stack.

This crate is **node 57 (0x39)**, not the factory default 63 — confirmed by a
bus scan. Pass `--node 57`; the tool's default is 63.

```bash
elmbpsu-can --iface can13 scan                      # probe node-guard on all 127 ids
elmbpsu-can --iface can13 --node 57 info            # who answered
elmbpsu-can --iface can13 --node 57 status          # config and branch states
elmbpsu-can --iface can13 --node 57 on 0            # slot 0 pos A, with read-back verify
elmbpsu-can --iface can13 --node 57 mon --branches 0
elmbpsu-can --iface can13 --node 57 on all
elmbpsu-can --iface can13 --node 57 off all
```

**Never point this at a bus `can-diag` reported as IN USE** — two CANopen
masters collide on SDO transfers, and you would be switching branches out from
under whoever else is on it.

Extras: `-v` traces every CAN frame, `dump` is a passive candump,
`nmt start|preop|reset` drives the NMT state machine, `--method sdo` uses
bitwise SDO writes to 0x6220 instead of the RPDO (works in PRE-OPERATIONAL,
handy when you suspect the node never reached OPERATIONAL).

`elmbpsu-selftest` exercises all of the above against a simulated ELMB — run it
to confirm the tool is sane before blaming the hardware.

## 4. The mapping, in one table

Derivation and sources: [docs/REFERENCE.md](docs/REFERENCE.md) §2–4.

```
        slot 0   slot 1   slot 2   slot 3   slot 4   slot 5   slot 6   slot 7
pos A     0        2        4        6        8       10       12       14
pos B     1        3        5        7        9       11       13       15

branch = 2*slot + (0 for position A/top, 1 for position B/bottom)
```

> **Bit N of the 16-bit DO word is branch N**, for all 16 branches.
> Branches 0–7 are port C, 8–15 are port A, word = `(portA << 8) | portC`.

Production crates are **1 = ON**; pre-2.0.0 crates are inverted and need
`--invert`. **This crate is a production one — do not use `--invert`.**

Monitoring, for branch *b* with `ch = 4*b − 2*(b mod 2)`: CAN voltage at `ch`,
AD voltage at `ch+1`, CAN current at `ch+4`, AD current at `ch+5`. Raw values
are signed microvolts:

```
voltage [V] = raw/1e6 * 100.0                    (100:1 divider on the module)
current [A] = (raw/1e6 - 2.5) * 5.0 / 0.625      (2.5 V zero, 5 A per 0.625 V)
```

Nominal per branch: 12.0 V on both rails, 20 mA CAN and 25 mA AD unloaded.
Current comes from a **LEM HX 05-P/SP2** Hall transducer inside the module —
5 A nominal, ±15 A range, 2.5 V at zero — so a reading outside 0.625–4.375 V at
the ADC pin is not a current at all. What each abnormal reading means is
tabulated in [docs/REFERENCE.md](docs/REFERENCE.md) §4.

## 5. The OPC-UA route

```bash
sudo /opt/labTempMonitor/bin/CanOpenOpcUa \
    --config_file          $CAN_PSU_CONFIG/config-elmbpsu.xml \
    --opcua_backend_config $CAN_PSU_CONFIG/ServerConfig-elmbpsu.xml
```

No terminal for `sudo` (a script, an agent, `ssh` without a tty)? Run the wrapper as
root instead: `elmbpsu-server`, `elmbpsu-smoketest` and `elmbpsu-cratescan` skip
`sudo` when already root and detach the server properly. Start it with the
**absolute** binary path as above — that is how the wrappers find the pid.

Use `/opt/labTempMonitor/`, the tagged `v0.10.1` the lab actually runs;
`/opt/CanOpenOpcUa/bin/` is a newer `-dirty` pipeline build. Both flags are
mandatory and **the server needs privileges** — full explanation of both traps
in [docs/REFERENCE.md](docs/REFERENCE.md) §6. Endpoint is
`opc.tcp://<host>:48012`, anonymous, security `None`; `kill <pid>` stops it
cleanly.

```bash
elmbpsu-opcua --endpoint opc.tcp://localhost:48012 status
elmbpsu-opcua on 0
elmbpsu-opcua off all
elmbpsu-opcua mon --branches 0-3
elmbpsu-opcua browse --depth 2
```

It resolves the `OPCUASERVER` namespace index at runtime, writes correctly-typed
Variants (quasar declares these nodes `BaseDataType`, so untyped writes are
rejected), and verifies every switch by reading 0x6200 back. `mon` defaults to
`--source tpdo`; `--source sdo` returns `n/a` on this crate.

Two test scripts drive the whole lifecycle themselves:

```bash
elmbpsu-smoketest                          # start server, scan bus, ping, stop
elmbpsu-cratescan -n 10 --json scan.json   # occupancy, switching, sensor health
```

`elmbpsu-cratescan` prints a slot map and one OK/FAIL line per module (`-v` for
the tables behind it) and **power-cycles every branch**; `--skip-switch-test`
makes it read-only. See [docs/QUICKSTART.md](docs/QUICKSTART.md).

## 6. If a branch still shows 0 V after a verified switch-on

0. **Read-back `0x0000` when you only asked for one branch** — the RPDO cache
   trap, not a hardware fault ([REFERENCE.md](docs/REFERENCE.md) §6). Cache and
   crate are in sync afterwards: re-issue, then `on all` to restore.
1. **Read-back mismatch.** The ELMB did not latch the write. Check
   `dioOutputMaskC`/`dioOutputMaskA` are `0xFF` (`status`); if not,
   `outmask 0xFF 0xFF --store`. Confirm the node was OPERATIONAL, try
   `--method sdo`.
2. **Read-back OK but no volts.** Fault is downstream: blown fuse, module not
   fully seated, protection tripped, defective switching element. Compare
   against a known-good module in the same slot.
3. **Trusting a multimeter.** The rails float and leave on the module's
   rear-side connector, reaching the outside world through crate cabling whose
   routing is installation-specific — hand-metering is not a check. Use the
   readout, [docs/REFERENCE.md](docs/REFERENCE.md) §5.
4. **Wrong polarity.** `on` gives nothing and `off` gives 12 V → old-style
   crate, add `--invert`. Not this one.
5. **Byte order.** A legacy generator in `fwElmbUser.ctl` labels RPDO1 byte 0 as
   port F, not port C. If exactly the wrong half of the branches respond, that
   is the tell — `--method sdo` sidesteps it.

An implausible **current** reading is a module fault, not a crate one — the
transducer is inside the module ([docs/REFERENCE.md](docs/REFERENCE.md) §4).

If `elmbpsu-cratescan` names a module in a slot you know is **empty**, check its
`!` notes: an undriven current input can drift into the transducer's 2.5 V band
and look like one. The scan discounts a reading that will not hold that level
and says so ([docs/REFERENCE.md](docs/REFERENCE.md) §4).

## 7. Making the crate come up powered

```bash
elmbpsu-can --iface can13 --node 57 on all
elmbpsu-can --iface can13 --node 57 outmask 0xFF 0xFF --store   # 0x1010:01 <- "save"
```

`doInitHigh` (0x2300) governs the power-up state; read it with `status` before
and after. On this crate it is already `0x01`.

## 8. Other ELMBs: temperature read-out, and finding what is on the bus

The same bus can carry temperature ELMBs (4 NTC thermistors on ADC channels 0–3,
as in the lab's own monitor). `elmb-probe` and `elmb-config` are generic — they
work on any ELMB, not just the PSU control one:

```bash
elmb-probe find --ifaces can13                         # nodes, firmware, SERIAL (which unit is it?)
elmb-probe --iface can13 --node 34 info                # lab-firmware check, ADC / TPDO3 set-up
elmb-probe --iface can13 --node 34 adc --expect 0-3    # all 64 channels, verdict, temperatures
elmb-probe ntc --ohm 11500                             # predict the ADC reading for a sensor you metered
elmb-config add-temp --node tempElmb --id 34 --channels 0-3   # server config + TEMP_1..4 variables
elmb-config set-id --node tempElmb --id 17                    # after swapping the ELMB
```

A working sensor reads **~28 mV** (11.5 kΩ, ~22 °C) and stays put; an open input
floats at 10–100 mV and drifts; a sensor held at ~0 V means no excitation reaches
it. Anything that talks SDO or starts a node refuses while a CanOpenOpcUa server
is configured on the port (`--force` to override), and a node it starts is always
put back to PRE-OPERATIONAL. The circuit, the failure signatures and the lessons
from the 2026-12-17 bench session — three ELMBs, three different outcomes — are in
[docs/TEMPERATURE.md](docs/TEMPERATURE.md).

### Hardware: connecting the temperature ELMB

**On the same CAN bus as the crate.** In the current configuration the temperature ELMB
is not on its own interface: it is a second node on the bus the crate's control ELMB
already uses (`can13`, 125 kbit/s). One SysTec port, one bus, two nodes with different
ids, and one server that serves both:

```
PC ── SysTec CAN-to-USB (can13, 125 kbit/s) ══ CAN bus ══╦══ crate control ELMB    node 57
                                                          ╚══ temperature ELMB      node 34  ── 4 NTCs (ch0-3)
```

- The two nodes must have **different ids**, and the id belongs to the unit that is plugged in,
  not to the position: swap the ELMB and it changes (`elmb-probe find` shows id and serial;
  `elmb-config set-id` updates the server config).
- The bus needs **120 Ω terminators at its two physical ends**, and the control bus has none
  built in ([docs/REFERENCE.md](docs/REFERENCE.md) §1). Adding a node does not change that.
- Only one master on the bus: while the server runs, `elmb-probe` refuses to talk SDO to it
  (§8 above, [docs/TEMPERATURE.md](docs/TEMPERATURE.md) §3). Stop the server first for bring-up.
- If you would rather not share the bus, give the sensors a second port:
  `elmb-config add-temp ... --bus tempBus --port can15`. Never `can9` (the lab's own monitor).

**Cabling.** The ELMB is connected to the temperature motherboard with the **ribbon cable
and the extender**, not plugged in directly. After any change, re-seat the connections
firmly: whether node 30's dead channels were a bad connector contact or a defective module is
still open ([docs/HANDOFF.md](docs/HANDOFF.md) §5).

**Sensors.** The motherboard is built for **NTC thermistors** (10 kΩ class), one per ADC
channel 0–3, each read through the board's resistor network: the lab's conversion assumes
**1 MΩ in series from 2.5 V**, so the ADC sees tens of millivolts (about 28 mV at 22 °C,
[docs/TEMPERATURE.md](docs/TEMPERATURE.md) §1). **Other sensor types need a different PCB with a
different resistor network** — the default board
and the default formula are for NTCs only. With a different network the conversion changes
too: `--series-ohm` for `elmb-probe adc` and `elmb-config add-temp` (the Steinhart–Hart
coefficients are those of a 10 kΩ NTC). Before connecting, meter each sensor *at the motherboard* and predict
the reading (`elmb-probe ntc --ohm 11500` → ~28 mV, ~22 °C).

**Not every ELMB works — check each one before you trust it.** Three ELMBs were tried on the same
motherboard and sensors on 2026-12-17; only one worked, and the two that did not failed differently:

| symptom | what it was | how you see it |
|---|---|---|
| ch0–3 pinned at ~0 V, **no emergency, flags normal** | silent fault: converts but no excitation reaches the sensors | only `elmb-probe adc --expect 0-3` (`pinned-low`); nothing is flagged, so the server's `TEMP_n` look Good |
| **no data** (no TPDO3) and an **emergency frame on every SYNC**, `00 50 90 01 …` | ADC fault, error 0x5000 / analog input | `elmb-probe adc` says `no-data`; the emergencies show in `candump` and the server log |
| ch0–3 steady at 25–30 mV | working | `ok` |

So: a missing emergency does not mean a healthy ELMB, and an ELMB that does send emergencies
is not usable until the fault is gone. Firmware did not separate good from bad. **Identify
units by serial** (the node id changes), keep a known-good ELMB (B154) to tell a bad module from a
bad motherboard — swap *only* the module and repeat — and run `elmb-probe find` then
`elmb-probe --iface can13 --node <id> adc --expect 0-3` after every swap. Details and the
open questions on E021 and B349: [docs/TEMPERATURE.md](docs/TEMPERATURE.md) §4–5,
[docs/HANDOFF.md](docs/HANDOFF.md) §5.

### Monitoring the temperatures (while the PSU test runs)

Once the temperature ELMB is in the server config, the server publishes one variable per
sensor (`TEMP_1..4` by default; on this bench `ambient`, `old_canpsu_1`, `old_canpsu_2`,
`new_can_psu`, ch0–3) and `elmbpsu_temp.py` reads them. Sensor **labels and limits** live in
[config/temperature-sensors.xml](config/temperature-sensors.xml) — the server's
`CalculatedVariable` only carries a name — and `elmb-config apply-sensors` keeps the
server config in step with it:

```bash
elmbpsu-temp read                                   # now, with labels; exit 1 on Bad / over the alarm limit
elmbpsu-temp log --csv run.csv                      # until Ctrl-C
elmbpsu-cratescan --use-running-server --temps --temp-csv t.csv --json scan.json   # temperatures with the scan
elmbpsu-web                                         # live plot at http://<host>:8080/ + CSV in data/temps-<time>.csv
./elmbpsu-web.sh start | stop | restart | status | log [-f]   # the same, in the background (no root, survives logout)
```

`elmbpsu-web` ([lib/elmbpsu_web.py](lib/elmbpsu_web.py)) is a standard-library HTTP server
around the same `TempMonitor`: one page (no CDN), sensor names/labels/limits from
`temperature-sensors.xml`, a CSV download button, `--port`, `--csv`, `--host 127.0.0.1` to
keep it local and `--demo` for simulated data. Plain HTTP, no login, read-only. To open it
from another machine: `sudo firewall-cmd --add-port=8080/tcp --permanent && sudo firewall-cmd --reload`.

```python
from elmbpsu_temp import TempMonitor
with TempMonitor.connect(endpoint, csv_path="run.csv") as tm:
    tm.mark("all branches ON")          # labelled row for correlating with test steps
    ...                                 # the PSU test; tm.tripped is set if an alarm limit is crossed
print(tm.summary_text())
```

Details, the label question and limits: [docs/TEMPERATURE.md](docs/TEMPERATURE.md) §7.

#### Procedure: start the live page

```bash
cd can_psu_test && source .venv/bin/activate
elmbpsu-server status                  # the OPC-UA server must be up (port 48012); start it as root if not
./elmbpsu-web.sh start                 # background; prints the page URL and the CSV path
./elmbpsu-web.sh status                # running? which pid, page, CSV
./elmbpsu-web.sh log -f                # what it is doing (Ctrl-C leaves it running)
./elmbpsu-web.sh stop
```

Open `http://<host>:8080/` (from another machine only after the firewall command above).
The first row appears within one SYNC interval (`syncIntervalMs`, 10 s) of starting. Where things live:

| what | where |
|---|---|
| pid file, server log | `data/elmbpsu-web.pid`, `data/elmbpsu-web.log` (the log is overwritten at each start) |
| readings | `data/temps-<start time>.csv`: a **new file at every start**, nothing is overwritten; `--csv` picks the name; the page's *Download CSV* button serves the current one |
| what the page shows | everything since the server was started, so a page reload loses nothing; a restart begins a new CSV and an empty plot |

The script does **not** survive a reboot — run `./elmbpsu-web.sh start` again (or ask for a cron
`@reboot` entry / systemd unit). Nothing on the page can change the hardware: it is read-only.

#### Procedure: rename or relabel a sensor

The OPC-UA variable name is part of the **server** config, so a rename needs **three** steps;
a label, location or limit needs only the last one:

```bash
$EDITOR config/temperature-sensors.xml       # name / label / location / warn / alarm
elmb-config --dry-run apply-sensors          # preview the change to config-elmbpsu.xml (--dry-run goes first)
elmb-config apply-sensors                    # write it  -- only needed if a NAME or CHANNEL changed
elmbpsu-server restart                       # as root: the server only reads its config at start
./elmbpsu-web.sh restart                     # the page reads the map at start (labels, limits, names)
elmbpsu-temp sensors                         # the map vs the server config: "consistent"?
elmbpsu-temp read                            # every sensor Good?
```

Names are letters, digits and `_`, starting with a letter, and unique; channels are unique. Skip the
server restart only if no name or channel changed. **Do the server restart before expecting readings**:
until then the running server still publishes the old names.

#### Troubleshooting: the page shows no readings

Run `./elmbpsu-web.sh log` and `elmbpsu-temp read`, then match the message (the red text under
the plot, and `elmbpsu-temp`'s output):

| you see | cause | fix |
|---|---|---|
| every sensor: *not in the OPC-UA server's address space* (`BadNodeIdUnknown`) | the sensors were renamed (or added) and the running server still has the old config | `elmbpsu-server restart`, then `./elmbpsu-web.sh restart` |
| *OPC-UA server not reachable*; `elmbpsu-temp read` fails to connect | server not running, or another port/host | `elmbpsu-server status` / `start`; `--endpoint` if it is elsewhere (`./elmbpsu-web.sh start --endpoint opc.tcp://host:port`) |
| connected, but *no new data for more than 60 s* | the server runs but the ELMB delivers nothing: not OPERATIONAL, SYNC not running, wrong node id, or a faulty ELMB | stop the server and `elmb-probe find`, `elmb-probe ... adc --expect 0-3`; see the faulty-ELMB table in "Hardware: connecting the temperature ELMB" above |
| *Bad (BadWaitingForInitialData)* for a few seconds after a server restart | normal: the server has not had its first ADC sweep yet | wait up to one SYNC interval (10 s); it clears by itself |
| one sensor *Bad* (`adcFlag` ≥ 128) | that channel's input is in error: sensor/connector | meter the sensor at the motherboard; `elmb-probe ... adc` |
| one sensor reads 0 or a frozen/odd value, **not** Bad | open or shorted input, or the no-excitation ELMB fault | same: judge by `elmb-probe adc --expect 0-3`, not by the page |
| `./elmbpsu-web.sh start` says the server exited: *Address already in use* | the port is taken (often by an earlier copy) | `./elmbpsu-web.sh status`; or `start --port 8081` |
| page does not load from another machine | firewall, or `--host 127.0.0.1` | the `firewall-cmd` line above |
