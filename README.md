# dashpi

A dedicated DPF gauge for a VAG 1.4 TDI EA288 (CUSB): a Raspberry Pi Zero W, a small Waveshare
e-paper HAT and a Bluetooth ELM327 (Vgate iCar Pro, Classic or BLE). The Pi finds the adapter
by itself. You change what it shows from your phone.

## The screen

| DPF (default) | Regenerating | Soot past the limit |
|---|---|---|
| ![](docs/screen-focus.png) | ![](docs/screen-regen.png) | ![](docs/screen-alert.png) |

| Tiles screen | Ignition off | Looking for the adapter |
|---|---|---|
| ![](docs/screen-tiles.png) | ![](docs/screen-offline.png) | ![](docs/screen-searching.png) |

- **Single-value screen** (the default): one large number with its title, a fill bar with %,
  and up to three small values underneath. Out of the box this is `ZAPLNĚNÍ DPF`: soot in grams,
  with DPF temperature and battery voltage below.
- **Regeneration:** the bottom row becomes an inverted `PROBÍHÁ REGENERACE` notice. On a tiles
  screen, the status bar becomes a taller `REGENERACE  NEVYPÍNAT` banner. If **Regen screen** is
  set, the display switches to that screen for as long as the regen lasts, whatever else was
  showing.
- **Alerts:** a value past `warn_above` / `warn_below` gets an inverted title with a warning
  triangle (single-value screen) or an inverted tile (tiles screen).
- **Offline:** with the ignition off or no adapter, a full-screen card shows the reason and the
  last soot and DPF readings. E-paper keeps the image with no power, so that card stays visible
  after you get out.
- **Screens:** up to 8, each a single-value screen or a tiles screen (1-3 main tiles, 0-4 bottom
  tiles, one status-bar value). You pick which one shows, or rotate through them every 10/30/60 s.
- **Language:** Czech (default) or English for the fixed texts. Sensor titles are your own text.

## Regeneration statistics

| Stats screen |
|---|
| ![](docs/screen-stats.png) |

The Pi watches the regen state and keeps statistics in `dashpi-stats.json` next to the config
file (writes are rare on purpose, for the SD card). They appear as ordinary sensors you can put
on any screen, and the default config adds a third screen with them:

- **Km since regen** - speed integrated into distance since the last finished regeneration.
- **Hours since regen.**
- **Duration of the last regeneration** and the **average duration**.
- **Count** of finished regenerations.

A burn shorter than 30 s counts as noise, not a regen. Distance is approximate: it is integrated
only while the adapter is connected, so fuel-cut coasting with the ignition off and the like are
simply missing.

## Phone app

| Live | Live, dark | Car |
|---|---|---|
| ![](docs/web-light.png) | ![](docs/web-dark.png) | ![](docs/web-car.png) |

The Pi serves one page at `http://<pi>:8080`. It needs no internet and no install. Values stream
live (Server-Sent Events). Every change saves itself about a second after you stop typing and
applies without a restart.

- **Live:** the panel image exactly as drawn, a regen banner, buttons to switch screens, and
  every sensor with its icon and health (Not in this car, No data, Stale). A stale sensor keeps
  its last reading, dimmed.
- **Screens:** add, edit, reorder and delete screens. Set rotation, the regen screen, regen
  detection, language, units, upside-down mounting and refresh rate.
- **Sensors:** turn sensors on or off, edit them, or add more from the built-in library. Each
  library group shows how many more sensors it has. You can also add a custom request.
- **Car:** the connected adapter (name, MAC, Classic or BLE, ELM version), **Search for
  adapters** with signal strength, a **Use** button for each result, and **Forget** to go back to
  auto-search. It also shows how many standard values the ECU reports, and a probe that sends one
  read request and decodes the reply byte by byte. **Save as sensor** turns a reply into a
  sensor.

**Safety:** only read requests are allowed, from the phone and from the CLI: modes `01`, `09`,
`22` and `ATRV`/`ATI`/`ATDP`. Requests that write, reset or run routines on the ECU (`2E`, `11`,
`31`, `10`, ...) are refused. Writes to the API must be JSON, so another website cannot change
settings from your phone's browser. The page is open to anyone on the Pi's Wi-Fi, so the Wi-Fi
password is the lock.

## Adapter: auto-find and auto-reconnect

With `bluetooth.mac` empty (the default) the Pi searches by itself:

1. It scans BLE and Classic for about 6 s each. It keeps devices that advertise the serial
   profile or whose name looks like an OBD adapter (`OBDII`, `Vgate`, `iCar`, `V-LINK`,
   `vLinker`, `Veepeak`, `OBDLink`, `Konnwei`, `Kiwi`, `Carista`, ...).
2. It ranks them: already paired first, then OBD-looking names, then signal strength. It tries
   the best four.
3. Classic adapters are paired automatically through BlueZ with PINs `1234`, `0000`, `6789` and
   `1111`, then marked trusted. BLE adapters (the iCar Pro 4.0 / "BT 4.0" units) need no
   pairing. The UART characteristics are detected for the common chip families (`FFF0`, `FFE0`,
   `18F0`, the Vgate `E7810A71` service), with a generic fallback.
4. The adapter must answer as an ELM327. The first one that does is saved (MAC, Classic or BLE,
   name) to the config, so later starts connect straight away.

After that:

- **Link lost:** it reconnects with backoff (2, 4, 8, 16, 30 s).
- **Silent link:** if the ECU stops answering for 60 s while it was up, it reconnects anyway.
- **Hung process:** the process pings the systemd watchdog. If it hangs for 60 s, systemd
  restarts it.
- **Unsupported PIDs:** on each connect it reads the ECU's supported-PID bitmaps (`0100`,
  `0120`, ...) and skips standard PIDs the car doesn't have. Those are retried every 10 min.
  Sensors that answer `NO DATA` three times in a row are retried every 2 min.
- **Polling order:** sensors on the screen being shown are polled at their own rate. Everything
  else is polled at most every 15 s, unless a phone has the page open. This keeps the visible
  numbers fresh on a slow adapter.
- **Fewer replies to wait for:** single-reply mode (`010C1`) is used when the adapter supports
  it, which saves the ELM's wait for more ECUs on every request.

From SSH: `python -m dashpi scan` lists adapters in range.

## Sensor library

| Group | Sensors |
|---|---|
| DPF | soot calculated / measured / alternative (VAG `22`), regen duration (VAG), DPF temp `017C`, exhaust temp `0178`, DPF pressure `017A` |
| Engine | RPM, load, coolant, oil temp, fuel rate, pedal, run time |
| Air | MAP, barometric, MAF, intake temp, ambient |
| Electrical | battery (adapter `ATRV`), ECU voltage `0142` |
| Trip | speed, fuel level, distance since codes cleared |

Entries marked **Unverified** are community reports for EA288/EDC17. Check them first (below).

## Desk test (no Pi, no car)

```sh
pip install Pillow
python -m dashpi run --sim --display png            # phone app on http://localhost:8080, frame in preview.png
python -m dashpi run --sim --sim-at 250 --display png --once   # one frame mid-regen
python -m unittest                                 # 21 tests, includes the HTTP API and SSE
```

The simulator runs a 300 s loop: soot climbs from 6 to 18 g, then a 60 s regen burns it off.
The Bluetooth link drops for 8 s every 180 s. It also simulates an ECU without some PIDs, and
an adapter search that finds two fake adapters.

## Code layout

```
config.json              hardware, screens, units, sensors (copied to /boot/firmware/dashpi.json on the Pi)
dashpi/bt.py             Bluetooth: Classic RFCOMM, BLE UART (bleak), scan, ranking, PIN pairing (BlueZ D-Bus)
dashpi/elm327.py         ELM327 setup, header switching, single-reply mode, reply parsing
dashpi/poller.py         per-sensor scheduling, priority polling, supported-PID detection, health
dashpi/app.py            main loop: auto-connect, watchdogs, screen choice, systemd notify
dashpi/library.py        built-in sensor library
dashpi/render.py         snapshot -> 1-bit image (pure function), Czech/English texts
dashpi/icons.py          vector icons drawn with Pillow, also served to the phone
dashpi/display.py        e-paper (partial + periodic full refresh) or PNG output
dashpi/config.py         validation (the trust boundary) and atomic save
dashpi/web.py            stdlib HTTP server thread, JSON API, Server-Sent Events
dashpi/sim.py            offline stand-in for the car and the adapter
dashpi/static/index.html the phone app: no build step, no external assets
dashpi/__main__.py       `run`, `scan` and `probe` commands
```

Only the main loop talks to the adapter. The web thread hands it config changes, probes and
scans through a queue, so polling and probing never interleave on the link.

## Sensor fields

| field | default | meaning |
|---|---|---|
| `name` | required | id, `a-z 0-9 _` |
| `cmd` | required | `010C`, `22114F` or `ATRV` |
| `header` | `elm.default_header` | CAN request ID. `7E0` = engine ECU |
| `start`, `length` | 0, 1 | payload bytes after the echoed mode and PID |
| `scale`, `offset`, `signed` | 1, 0, false | `value = int(bytes) * scale + offset` |
| `label`, `title`, `unit`, `decimals`, `icon` | | display. `title` is the single-value screen heading. `°C` and `km/h` follow the unit setting |
| `warn_above`, `warn_below` | off | alert outside this range |
| `bar_max` | off | fill bar and % toward this value |
| `interval_s`, `stale_s` | 3, 3x interval | poll rate. Older values show `--` on the panel |
| `verify`, `enabled` | false, true | `verify` shows the Unverified badge |

Icons: `temp battery dpf flame gauge oil link warn engine road air`.

## VAG DPF values: verify them first

There is no published, verified list of DPF data IDs for the CUSB. Owner reports for EA288/EDC17
engines give `22114F` as calculated soot mass (`(A*256+B)/100` g), `22208C` / `22208B` as
measured soot mass, and `22207D` as regen duration, all on header `7E0`
([t6forum](https://www.t6forum.com/threads/vw-t6-custom-pid-codes-for-dpf.33964/),
[audiownersclub](https://www.audiownersclub.com/forums/topic/31633-extended-diagnostic-pids/)). Those
posts disagree on scaling. The shipped config uses `22114F` and marks it unverified. Before you
trust it:

1. Ignition on. On the phone, open **Car** and tap *Soot calc (VAG)*, *Soot meas (VAG)* and *Soot
   alt (VAG)*.
2. Compare with the measured values in VCDS or OBDeleven. Adjust the scale until they match.
3. To scan for more IDs (regen status, km since last regen, differential pressure), run
   `python -m dashpi probe 221100-11FF` over SSH. It prints every ID that answers.
4. Set the soot sensor's **Bar full at** to the load at which your ECU starts a regen. The
   default of 20 g is a placeholder.
5. If you find a regen-status ID, add it as a sensor and pick it under **Regeneration
   detection**. Until then, a regen is inferred from DPF temperature above 500 °C.

DPF temperature uses standard PID `017C`. If your ECU does not answer it, switch to exhaust temp
`0178` from the library. The `017A` pressure scaling is not verified either.

## Panel model

I can't find a 2.5" Waveshare e-paper HAT. The nearest are the 2.13" (250x122: `epd2in13_V4` on
current boards, `V3`/`V2` on older ones) and the 2.66" (296x152, `epd2in66`). Check the label on
yours and set `display.epd_module`. The layout scales to whatever size the driver reports.

- **Partial refresh:** the panel redraws in place every `refresh_s` (2 s by default).
- **Full refresh:** every 60 updates, every 10 min and on screen change, to clear ghosting.
- **Drivers without partial refresh:** these flash on every change. Set the refresh to 10 s or
  more.

## Raspberry Pi OS setup (Bookworm or later, Lite)

1. **SPI and packages.** Install Pillow and bleak from apt; building them with pip on a Zero
   takes a very long time.

   ```sh
   sudo raspi-config nonint do_spi 0
   sudo apt install -y git python3-venv python3-pil python3-spidev python3-gpiozero python3-bleak fonts-dejavu-core bluez
   sudo usermod -aG bluetooth $USER      # pairing over D-Bus; log out and in afterwards
   git clone --depth 1 --filter=blob:none --sparse https://github.com/waveshareteam/e-Paper.git ~/e-Paper
   git -C ~/e-Paper sparse-checkout set RaspberryPi_JetsonNano/python
   ```

2. **Project and venv.**

   ```sh
   ssh <user>@<pi> mkdir -p dashpi && scp -r dashpi config.json systemd <user>@<pi>:~/dashpi/
   cd ~/dashpi
   python3 -m venv --system-site-packages .venv
   .venv/bin/pip install ~/e-Paper/RaspberryPi_JetsonNano/python
   .venv/bin/python -m dashpi run --sim --once      # the panel should show a SIM frame
   ```

3. **Adapter.** Plug it in, ignition on, and run `.venv/bin/python -m dashpi scan`. You should see
   your iCar listed. There is nothing else to do: the service finds it, pairs if needed and
   remembers it. To pin a particular adapter, pick it under **Car** on the phone, or set
   `bluetooth.mac` (and `kind`: `classic` or `ble`) in the config.

4. **Wi-Fi for the phone.** Make the Pi its own hotspot, so it works in the car without your
   phone sharing data:

   ```sh
   sudo nmcli dev wifi hotspot ifname wlan0 con-name dashpi-ap ssid dashpi password '<long passphrase>'
   sudo nmcli con modify dashpi-ap connection.autoconnect yes connection.autoconnect-priority 10
   ```

   On the phone, join `dashpi`, keep the connection when Android says "no internet", and open
   `http://10.42.0.1:8080`. Add it to the home screen.

5. **Config and service.** The config lives on the boot partition, which stays writable under
   the overlay.

   ```sh
   sudo cp ~/dashpi/config.json /boot/firmware/dashpi.json
   sudo chown $USER /boot/firmware/dashpi.json
   # edit User= and the paths in systemd/dashpi.service
   sudo cp systemd/dashpi.service /etc/systemd/system/
   sudo systemctl daemon-reload && sudo systemctl enable --now dashpi
   journalctl -u dashpi -f
   ```

   The service is `Type=notify` with a 60 s watchdog and `Restart=always`.

6. **Protect the SD card** once everything above works:

   ```sh
   sudo sed -i 's/^#\?Storage=.*/Storage=volatile/' /etc/systemd/journald.conf
   sudo systemctl disable --now dphys-swapfile 2>/dev/null || true
   sudo raspi-config   # Performance > Overlay File System: enable; boot partition write-protect: NO
   ```

   The overlay makes the system partition read-only, so cutting power at ignition-off cannot
   corrupt it. Phone changes go to `/boot/firmware/dashpi.json` by writing a temp file and
   renaming it, so a power cut mid-save keeps the previous config.

   **Before enabling the overlay:** pair the adapter at least once (let the service find it),
   and set up the hotspot. Both are stored on the read-only side and are lost at reboot if done
   afterwards. The remembered adapter MAC is in the config, so that part survives either way.

## Power and car notes

- **Power:** use an ignition-switched 12 V socket and a decent USB adapter (5.1 V, 1 A or more).
  The Zero W draws about 0.2 A. Cranking may reboot it, which is harmless with the overlay.
  Expect 30-45 s from power-on to the first frame.
- **Adapter drain:** OBD pin 16 is always live. The Vgate iCar Pro sleeps by itself. Unplug
  cheap clones if the car will sit for days.
- **One radio:** the Zero W shares one radio between Wi-Fi and Bluetooth, and light web traffic
  is fine. If the log shows frequent `link lost` lines, set `web.enabled` to `false` and add
  `dtoverlay=disable-wifi` to `/boot/firmware/config.txt`.
- **Mounting:** keep the display clear of the airbag cover, the steering column's travel and the
  warning lights. Route the cable away from the pedals.

## Not included

- 29-bit CAN headers.
- Logging to disk, to spare the SD card.
- Clearing codes or forcing a regen: write requests are refused on purpose.
