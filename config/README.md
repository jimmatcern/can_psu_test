# Configuration

Two files, both read by `CanOpenOpcUa` at startup. Neither is read by
`tests/can_diag.py` or by the tools in [../lib/](../lib/) — those take
everything on the command line.

```bash
sudo /opt/labTempMonitor/bin/CanOpenOpcUa \
    --config_file          $PWD/config/config-elmbpsu.xml \
    --opcua_backend_config $PWD/config/ServerConfig-elmbpsu.xml
```

Both flags are mandatory: `--opcua_backend_config` defaults to the
`ServerConfig.xml` sitting next to the *binary*, not to your working directory.

## `config-elmbpsu.xml` — the crate

What the server talks to, and what it publishes. Self-contained: it does not
pull in the `CANopen_def_STDELMB_*.xmle` entity files, so there is no DTD path
to get wrong. **The four values you actually change:**

| where | attribute | current | change it when |
|-------|-----------|---------|----------------|
| `<Bus>` | `port` | `can13` | you use a different CAN interface. Pick one `../tests/can_diag.py` reports as FREE. |
| `<Bus>` | `settings` | `125k` | the crate is not at the 125 kbit/s ELMB PSU default. Must be a real bitrate — see below. |
| `<Node>` | `id` | `57` | you move to a different crate. **Confirm with a bus scan, never assume.** 63 is only the factory default; this crate is not on it. |
| `<Bus>` | `syncIntervalMs` | `10000` | you want faster analog sampling. TPDO3 delivers one full 64-channel scan per SYNC, so this is the `mon --source tpdo` refresh period. Drop to ~1000 to watch a fast-changing rail. |

```bash
../tests/can_diag.py                            # which port is free
../lib/elmbpsu_can.py --iface can13 scan        # which node id answers
```

`<Bus name>` (`psuCtrlBus`) and `<Node name>` (`psuCrate1`) are labels only, but
they become the first two elements of every OPC-UA node id, so
`../lib/elmbpsu_opcua.py` needs `--bus` / `--node` if you rename them.

**`settings="125k"` requires privileges, and `DontConfigure` is not a way out** —
it fails `EINVAL` and **leaves your port DOWN**. Run the server under `sudo`, or
give a private copy `CAP_NET_ADMIN`. Full explanation in
[../docs/REFERENCE.md](../docs/REFERENCE.md) §6.

Other bus providers: for an AnaGate set `provider="an"` and put the AnaGate
address in `port`. `provider="sock"` is SocketCAN.

## Temperature ELMB nodes — edit with `elmb-config`

A temperature ELMB (4 NTCs on ADC channels 0–3) is a second `<Node>` on the same
bus, plus one `CalculatedVariable` per sensor — about 60 generated lines. Do not
hand-edit them; `lib/elmb_config.py` (`elmb-config`) writes them from the lab's own
definitions and keeps every comment in the file:

```bash
elmb-config show                                              # buses, nodes, calculated variables
elmb-config add-temp --node tempElmb --id 34 --channels 0-3   # --replace to regenerate
elmb-config add-temp ... --bus tempBus --port can15           # on its own bus / another port
elmb-config set-id   --node tempElmb --id 17                  # after swapping the ELMB
elmb-config set-port --bus psuCtrlBus --port can13            # after moving it
```

Every command takes `--dry-run` (prints the diff, writes nothing) and refuses a
duplicate node id on one bus, an existing name, or XML that no longer parses.
Restart the server afterwards. Confirm the id with `elmb-probe find` — it changes
when the ELMB is swapped, and the **serial** tells you which unit you have.

### Sensor labels: `temperature-sensors.xml`

The server config can only name a sensor (`CalculatedVariable/@name`, which becomes the
OPC-UA node id); it has no description field. `temperature-sensors.xml` carries the rest
— label, location, warn/alarm limits, which ELMB channel — and is the source for the
calculated variables:

```bash
elmb-config apply-sensors --dry-run    # then without --dry-run; restart the server if a name or channel changed
elmbpsu-temp sensors                   # the map, and whether it matches config-elmbpsu.xml
```

Edit the names/channels there, not in the calculated variables. Labels, locations and
limits are read only by `lib/elmbpsu_temp.py`; changing them needs no server restart.
[docs/TEMPERATURE.md](../docs/TEMPERATURE.md) §7.

| what | where | default |
|---|---|---|
| node id | `Node/@id` | from `elmb-probe find` |
| series resistor in the NTC divider | `--series-ohm` | 1 MΩ (the lab's); the formula text carries it |
| sensor channels | `--channels` | 0–3 → `TEMP_1`..`TEMP_4` |

`TEMP_n` appear as top-level objects in the address space; each is itself a
Variable, in °C, Good only while `adcFlag < 128`.

## `ServerConfig-elmbpsu.xml` — the OPC-UA endpoint

A copy of `/opt/labTempMonitor/bin/ServerConfig.xml` with **one line changed**:

```xml
<Url>opc.tcp://[NodeName]:48012</Url>     <!-- was 33815 -->
```

33815 is **not** an option — the lab temperature monitor has held it since July.
If 48012 is also taken (check with `../tests/can_diag.py`), pick another port
here.

`[NodeName]` is a placeholder the server substitutes with the host name.
Everything else is stock: security policy `None`,
`<EnableAnonymous>true</EnableAnonymous>`, and the PKI paths under
`/localdisk/tmp/PKI/` already exist and are world-writable, so there is no
certificate work to do.

## Checking a change

`setup.sh` verifies both files are well-formed. By hand:

```bash
python3 -c "import xml.dom.minidom as m; m.parse('config/config-elmbpsu.xml')"
```

`config-elmbpsu.xml` also validates against
`/opt/CanOpenOpcUa/Configuration/Configuration.xsd`. One trap when editing its
comments: a double hyphen cannot appear inside an XML comment, so command-line
flags are spelled out in prose there rather than written with their leading
dashes.
