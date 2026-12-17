# ELMB PSU — quick test

Assumes the control ELMB is wired to your CAN interface and both ends of the
control bus are terminated with 120 Ω — the crate does not terminate it for you.

Background: [REFERENCE.md](REFERENCE.md). State of this crate:
[HANDOFF.md](HANDOFF.md).

### 0. One-time setup

```bash
cd ~/can_psu_test
./setup.sh
source .venv/bin/activate      # re-activate in every new terminal
```

### 1. Find a CAN port that is actually free

Shared machine: a second CANopen master on someone else's bus will collide with
theirs. `tests/can_diag.py` is read-only — configures nothing, transmits nothing.

```bash
./tests/can_diag.py
```

Take an interface from the `FREE` line of its verdict. Everything below writes
it as `can13`. **`can9` is the lab temperature monitor — never take it.**

### 2. Bring up the CAN interface

ELMB PSU default is 125 kbit/s.

```bash
elmbpsu-can --iface can13 linkup        # or: ip link set down / type can bitrate 125000 / up
ip -details -statistics link show can13
```

Want `state ERROR-ACTIVE` and a non-zero bitrate. `BUS-OFF`, or
`error-warning`/`error-passive` counters climbing, means wiring or termination
trouble — fix that first.

Optional if you are starting the server (step 3 sets the bitrate itself).
Required for `elmbpsu-can`, which never touches link config. From Python:
`bring_up_can("can13")` in `elmbpsu_can`.

### 3. Start the OPC-UA server

`config/config-elmbpsu.xml` is already `port="can13"`, `settings="125k"`,
`id="57"`. Change `Bus/@port` for a different interface and `Node/@id` if your
scan (step 4) reports a different node — [../config/README.md](../config/README.md)
lists everything worth changing.

**It must run with privileges** (as root it needs no `sudo`: `elmbpsu-server`, the smoke
test and the crate scan detect that — useful where `sudo` has no terminal to ask on), and
`DontConfigure` is not a way out — without
them the CAN device never opens, every frame fails `UNKNOWN_SEND_ERROR`, and
**the OPC-UA endpoint still opens, which makes it easy to miss**
([REFERENCE.md](REFERENCE.md) §6). `--opcua_backend_config` is likewise **not
optional**, despite `--help`: its default declares port 33815, held by the lab
temperature monitor since July.

Foreground, watching the SDO traffic (Ctrl-C stops it; drive the client from a
second terminal):

```bash
sudo /opt/labTempMonitor/bin/CanOpenOpcUa \
    --config_file          $CAN_PSU_CONFIG/config-elmbpsu.xml \
    --opcua_backend_config $CAN_PSU_CONFIG/ServerConfig-elmbpsu.xml \
    --lSdo INF --lNodeMgmt INF --print_cobids_tables
```

`--l<Component> <ERR|WRN|INF|DBG|TRC>` sets a per-component log level;
`--help` lists the components.

Detached: prefix `nohup`, append `> server.log 2>&1 &`, then `tail -f
server.log`. Not as root: `setcap cap_net_admin+ep` on a private copy of the
binary.

It listens on `opc.tcp://<host>:48012`, anonymous, no security. Add
`--endpoint opc.tcp://HOST:48012` to the commands below if it is not local.
`kill <pid>` stops it cleanly.

Sanity check while it starts: the node table should show a real `SW Version`.
`?.?` means it never exchanged a frame with the crate — wrong node id, or the
privilege failure above.

**Or let Python own the lifecycle:**

```bash
elmbpsu-server start --wait-ready    # blocks until the endpoint opens
elmbpsu-server status
elmbpsu-server stop
```

```python
from elmbpsu_server import OpcUaServer
with OpcUaServer() as server:            # start() on entry, stop() on exit
    server.wait_ready()
    ...                                   # drive elmbpsu_opcua.PsuCrate here
```

`--wait-ready` watches `server.log` for `Opened endpoint` rather than
TCP-probing: the endpoint URL substitutes `[NodeName]` with the **hostname**,
which need not resolve to `127.0.0.1`, so probing loopback can spin for the
whole timeout while the server is up and healthy.

The endpoint opening is **not** the crate answering — reads return
`BadWaitingForInitialData` for up to a node-guard or SYNC period afterwards
([REFERENCE.md](REFERENCE.md) §6). `PsuCrate.wait_ready()` covers that.

### 4. Debug the CAN bus (only if step 5 comes back empty)

```bash
candump -ta can13
```

You should see the server's SYNC and node-guard requests going out, and replies
from `0x700 + node` — `739` for node 57. If nothing comes back, stop the server
and probe every node id directly:

```bash
elmbpsu-can --iface can13 scan
```

`elmb-probe find --ifaces can13` does the same scan and also prints each node's
firmware and **serial number** — use it when the ELMB has been swapped or moved.

**Do not run `elmbpsu-can` commands other than `scan` and `dump` while the
server is running** — two CANopen masters on one node will confuse each other.

### 5. Does the crate answer?

Want `NMT state: OPERATIONAL` and both `dioOutputMask` values at `0xFF` — the
crate is talking and its output pins really are outputs.

```bash
elmbpsu-opcua status
elmbpsu-opcua ping                      # cheaper: one stateAsText read
```

Or without the server at all (note `--node 57`; the tool's default is the
factory 63):

```bash
elmbpsu-can --iface can13 --node 57 info
elmbpsu-can --iface can13 --node 57 status
```

Branch states depend on `doInitHigh`, `0x01` here, so a freshly power-cycled
crate comes up with **all sixteen branches ON**. If a previous session left some
off, `elmbpsu-opcua on all` restores them.

### 6. Switch one branch on, then off

Branch 0 is slot 0, top connector. Each command re-reads the ELMB afterwards and
prints `read-back OK` only if the hardware really latched it.

```bash
elmbpsu-opcua on 0
elmbpsu-opcua off 0
```

**Do not try to confirm this with a multimeter.** The rails float and leave on
the module's rear-side connector, reaching the outside world through crate
cabling whose routing is installation-specific — step 7 is the check
([REFERENCE.md](REFERENCE.md) §5).

### 7. Read the voltage and current

```bash
elmbpsu-opcua on 0
elmbpsu-opcua mon --branches 0
```

Expect ~12 V on both rails and small currents (~20 mA CAN, ~25 mA AD) unloaded.
~0.01 V with about −19.8 A is an **empty slot**, not a fault: the current
transducer is in the module, so with no module nothing drives that input
([REFERENCE.md](REFERENCE.md) §4 has the full pattern table).

`mon` defaults to `--source tpdo`; `--source sdo` returns `n/a` on this crate.
TPDO3 refreshes once per SYNC, i.e. every `syncIntervalMs` — 10 s by default, so
drop it to ~1000 in the config if you are watching something change.

### Done

```bash
elmbpsu-opcua off all
```

---

### One-shot bring-up check

`tests/smoke_test.py` does steps 3–5: starts the server, bus-scans and prints
the node id(s) found, pings the crate through the server, then always stops the
server on the way out — success, a failed check, Ctrl-C, or any error. It
terminates on an empty bus or a failed ping.

```bash
elmbpsu-smoketest
```

### Full crate scan

Once the smoke test passes, `elmbpsu-cratescan` characterises the crate: which
slots hold a module, whether each branch switches off and back on, and whether
the sensors read sensibly. It starts and stops its own server.

```bash
elmbpsu-cratescan
```

```
  [0]  <-- populated
  [1]
  ...
  Module 0: OK
  Module 1: FAIL (fails to turn on: branches 2, 3 CAN V+AD V = 0.00 V)
  Module 2: FAIL (current sensor does not work: branches 4, 5 AD I = 0.31 V at the ADC pin)
```

Exit status **0** clean, **1** a module is faulty, **2** something could not be
judged — re-run. Findings are per slot because a module spans two branches, and
a fault it names is a **module** fault: the divider and the transducer are both
in the module, so the crate is not in the signal path
([REFERENCE.md](REFERENCE.md) §4).

A slot counts as populated only on evidence that survives a second look: a rail
that actually came up, or two sense lines holding the transducer's 2.5 V zero
across the repeat scans. A single current input near that zero is not enough —
an undriven input is high impedance and can drift into the band. Where one did,
the report says so on a `!` line rather than leaving the slot silently empty.

**It power-cycles every branch**, and takes ~150 s — it waits out the ELMB's own
sampling sweep after each switch ([REFERENCE.md](REFERENCE.md) §6). `--help` has
the read-only mode, the thresholds and the rest.

---

If a switch reports `READ-BACK MISMATCH`, or `mon` shows 0 V while the state
says ON, work down the ladder in [../README.md](../README.md) §6. The first
entry — read-back `0x0000` when you asked for one branch — is the RPDO cache
trap, not a hardware fault.

---

### A temperature ELMB on the same bus

```bash
elmb-probe find --ifaces can13                           # id + serial of every node
elmb-probe --iface can13 --node 34 adc --expect 0-3      # needs the OPC-UA server stopped
elmb-config add-temp --node tempElmb --id 34 --channels 0-3 && elmbpsu-server start --wait-ready
```

Good sensors read ~28 mV at room temperature, steady; `TEMP_1`..`TEMP_4` appear in
the server. Failure signatures and the procedure in full:
[TEMPERATURE.md](TEMPERATURE.md).

Read and log them (with labels and alarm limits from `config/temperature-sensors.xml`),
also during the crate scan:

```bash
elmbpsu-temp read
elmbpsu-cratescan --use-running-server --temps --temp-csv scan_temps.csv
./elmbpsu-web.sh start                  # live plot on http://<host>:8080/, CSV in data/
```

Sensors renamed in the map? Restart the server too — see the README, *Monitoring the temperatures*.

