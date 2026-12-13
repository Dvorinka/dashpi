# dashpi

A dedicated DPF gauge built around a Raspberry Pi Zero W, a small Waveshare e-paper HAT and a
Bluetooth ELM327 (Vgate iCar Pro, Classic or BLE). The Pi finds the adapter by itself. You change
what it shows from your phone.

Developed on a VAG 1.4 TDI (EA288/CUSB). Everything standard (temperatures, RPM, speed, voltages)
works on any OBD-II diesel, and the phone app can scan the car for the manufacturer-specific soot
and regeneration data IDs, so other cars can be adopted without guesswork.

## Quick start: the ready-made image

The fastest path is the pre-built Raspberry Pi OS image from the
[releases page](https://github.com/Dvorinka/dashpi/releases): everything is installed, the hotspot,
the service and the watchdog are already configured, and the Pi needs no internet at any point.

1. Download `dashpi-*-raspios-*-armhf-lite.img.xz` and flash it to a microSD card (Raspberry Pi
   Imager or balenaEtcher; both write `.xz` images directly).
2. Put the card in the Pi Zero W with the e-paper HAT attached and power it. First boot takes
   about two minutes (the filesystem expands to fill the card, then the service starts).
3. On your phone, join the Wi-Fi **`dashpi`** (password **`dashpi-obd`** — change it, see below)
   and open **http://10.42.0.1:8080**. Add the page to your home screen.
4. Plug the ELM327 into the car, ignition on. The Pi finds it, pairs if needed and remembers it.
   First pairing can take a minute; later boots connect in seconds.
5. SSH is enabled for maintenance: `ssh pi@10.42.0.1` (user `pi`, password `dashpi` — change it
   with `passwd`).

The image's config seed is `/boot/firmware/dashpi.json`; every phone edit is saved there. The rest
of this README is the manual setup and the reference documentation.

## The screen

| DPF (default) | Regenerating | Soot past the limit |
|---|---|---|
| ![](docs/screen-focus.png) | ![](docs/screen-regen.png) | ![](docs/screen-alert.png) |

| Tiles screen | Ignition off | Looking for the adapter |
|---|---|---|
| ![](docs/screen-tiles.png) | ![](docs/screen-offline.png) | ![](docs/screen-searching.png) |

- **Single-value screen** (the default): one large number with its title, a fill bar with %,
  and up to three small values underneath. Out of the box this is `DPF SOOT LOAD`: soot in grams,
  with DPF temperature and battery voltage below.
- **Regeneration:** the bottom row becomes an inverted `REGENERATING` notice. On a tiles
  screen, the status bar becomes a taller `REGEN  KEEP DRIVING` banner. If **Regen screen** is
  set, the display switches to that screen for as long as the regen lasts, whatever else was
  showing.
- **Alerts:** a value past `warn_above` / `warn_below` gets an inverted title with a warning
  triangle (single-value screen) or an inverted tile (tiles screen).
- **Offline:** with the ignition off or no adapter, a full-screen card shows the reason and the
  last soot and DPF readings. E-paper keeps the image with no power, so that card stays visible
  after you get out.
- **Screens:** up to 8, each a single-value screen or a tiles screen (1-3 main tiles, 0-4 bottom
  tiles, one status-bar value). You pick which one shows, or rotate through them every 10/30/60 s.
- **Language:** English (default) or Czech across both the e-paper display (fixed texts and
  built-in sensor names/titles) and the phone app, switchable from the header pill or
  **Screens > Display**. Custom sensor titles stay untouched.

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
- **Soot load at the start of a regeneration** (average). This is measured from your own car: after
  a few regens it tells you the real trigger level, so you can replace the placeholder **Bar full
  at** with fact. It is sampled when the detection fires, so it reads slightly low. Pick the soot
  sensor it watches under **Regeneration detection**.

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
  detection, language (also switchable from the header), units, e-paper mode (white or dark
  inverted), phone app theme (Auto / Light / Dark), orientation, onboard LED and refresh rate.
- **Sensors:** turn sensors on or off, edit them, or add more from the built-in library. Each
  library group shows how many more sensors it has. You can also add a custom request.
- **Car:** the connected adapter (name, MAC, Classic or BLE, ELM version), **Search for
  adapters** with signal strength, a **Use** button for each result, and **Forget** to go back to
  auto-search. It also shows how many standard values the ECU reports, a **data-ID scanner** that
  asks the ECU about a whole range of mode-22 IDs in the background and lists everything that
  answers (how you find your car's soot and regen values - see below), and a probe that sends one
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
python -m unittest                                 # 58 tests, includes the HTTP API, SSE, the scanner, the LED and i18n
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
dashpi/library.py        built-in sensor library and English/Czech labels/titles
dashpi/render.py         snapshot -> 1-bit image (pure function), English/Czech texts
dashpi/icons.py          vector icons drawn with Pillow, also served to the phone
dashpi/display.py        e-paper (partial + periodic full refresh) or PNG output
dashpi/led.py            onboard LED control through sysfs, in-process blink patterns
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

## Soot and regen data IDs: find them on your car

Standard OBD-II (mode `01`) covers temperatures, pressures, engine and electrical values on every
car, and dashpi skips whatever the ECU says it lacks. Soot mass and regeneration state are
manufacturer-specific UDS data IDs (mode `22`) instead, and no public verified list exists for
most cars. So dashpi ships community-reported values for VAG EA288/EDC17 and, more importantly,
can discover what your own car answers:

1. Ignition on. On the phone, open **Car > Scan for data IDs** and scan a range - the two VAG
   presets are a good start on any VAG diesel. Scanning runs between normal polls and takes a few
   minutes for a full 256-ID range; everything that answers is listed with its raw bytes.
2. Each hit shows the first two bytes interpreted three ways (raw, /10, /100). Tap the
   interpretation that matches what VCDS, OBDeleven or a scan tool shows for the same value - the
   tap saves it as a sensor with that scaling. Marked **Unverified** until you confirm it.
3. Narrow the search before scanning wide ranges: owner forums for your car usually name a few
   candidate IDs. Scan a small window around them. For non-VAG cars this is the way in - any
   read-only `22xxxx` range is accepted.
4. Over SSH, `python -m dashpi probe 221100-11FF` does the same in a terminal and prints every ID
   that answers.

What is known for VAG EA288/EDC17 (CUSB included), from owner reports that disagree on scaling
([t6forum](https://www.t6forum.com/threads/vw-t6-custom-pid-codes-for-dpf.33964/),
[audiownersclub](https://www.audiownersclub.com/forums/topic/31633-extended-diagnostic-pids/)):
`22114F` calculated soot mass, `22208C` / `22208B` measured soot mass (all `(A*256+B)/100` g,
header `7E0`), `22207D` regen duration. The shipped config uses `22114F` and marks it unverified.
Verify against a scan tool before trusting it.

Once soot works:

- **Regeneration detection:** if you find a real regen-status ID, pick it under **Regeneration
  detection** and you are done. Otherwise detection falls back to DPF temperature: a regen starts
  at **Regeneration at or above** (default 500 °C - active regens run 550-650 °C, temperatures
  normal driving never reaches at the DPF inlet) and is held until the temperature drops below
  **Ends below** (default 50 °C lower). The hysteresis band keeps a borderline reading from
  flipping the state back and forth and splitting one regen into several.
- **Bar full at:** leave the placeholder alone for the first weeks. The statistics learn the soot
  load at which your ECU actually starts regenerating (the `stat_start_g` sensor) - then set the
  bar to that.
- DPF temperature uses standard PID `017C`. If your ECU does not answer it, switch to exhaust
  temp `0178` from the library. The `017A` pressure scaling is not verified either.

## Panel model

I can't find a 2.5" Waveshare e-paper HAT. The nearest are the 2.13" (250x122: `epd2in13_V4` on
current boards, `V3`/`V2` on older ones) and the 2.66" (296x152, `epd2in66`). Check the label on
yours and set `display.epd_module`. The layout scales to whatever size the driver reports.

- **Dark / inverted mode:** switch between **White** (default) and **Dark (inverted)** in
  **Screens > Display** (or `display.invert: true` in config) for white text on a black
  background at night; toggling performs a full refresh to clear ghosting.
- **Orientation:** 0°/90°/180°/270°, settable from the phone. 90° and 270° are for a vertically
  mounted panel: the layout reflows into portrait (stacked rows, the unit drops under the big
  number) instead of just turning sideways.
- **Partial refresh:** the panel redraws in place every `refresh_s` (2 s by default).
- **Full refresh:** every 60 updates, every 10 min and on screen change, to clear ghosting.
- **Drivers without partial refresh:** these flash on every change. Set the refresh to 10 s or
  more.

## Onboard LED

The Pi's green LED is configurable from the phone (**Screens > Display**):

- **SD activity** - the kernel default, flashes with card access. We never touch it in this mode.
- **Off** - dark, for a clean dashboard at night.
- **On** - solid.
- **Status** (the default) - solid when connected and polling, **fast blink during a
  regeneration**, slow blink while searching or connecting, dark when the ignition is off or no
  adapter is in range. A glance at the Pi tells you what the display would.

The LED is driven through sysfs (`/sys/class/leds/ACT`), which is root-only by default. The
pre-built image ships a udev rule opening it to the service; on a **manual install** do:

```sh
echo 'ACTION=="add", SUBSYSTEM=="leds", RUN+="/bin/chmod 666 /sys/class/leds/%k/brightness /sys/class/leds/%k/trigger"' | sudo tee /etc/udev/rules.d/90-dashpi-led.rules
sudo udevadm control --reload && sudo udevadm trigger --subsystem-match=leds
```

Without the rule everything works except the LED stays in SD-activity mode. Blinking is done by
the dashpi process itself rather than the kernel timer trigger, so no further permissions are
needed.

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
