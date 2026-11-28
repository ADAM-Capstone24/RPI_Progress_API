# DSIF live-progress HMI (Raspberry Pi)

Shows where a running DSIF job is, live, on the 7" touchscreen next to the machine:
the toolpath from above with both tools, contour / Z / planned gap / time left, and
two hands that reach for each other as the job progresses (they touch at 100 %).

```
 PC (toolpath pipeline)                Raspberry Pi 4                       Duet board
 part.nc ──────── send_gcode.py ───────────────────────────────────────────▶ runs the job
 part_job.json ── send_gcode.py ──▶ ~/gcodes/                                   │
                                     server.py ◀── reads status 4×/s (read-only) ┘
                                       │  (Ethernet, via the router)
                                       └─▶ Chromium full screen on the touchscreen
                                           (and http://<pi address>:8080 on any laptop)
```

**It is view-only.** The Pi never sends commands to the Duet. The screen is not an
emergency stop: always use the hardwired E-stop.

Everything here uses only Python's standard library: nothing to `pip install` on the Pi.

---

## Setting up the Pi (once)

### 1. Prepare the Pi
1. With **Raspberry Pi Imager** on a PC, write **Raspberry Pi OS (64-bit), with desktop**
   to the SD card. In Imager's settings: set a username and password, and turn on **SSH**.
2. Plug in the touchscreen, connect the Pi to the router with Ethernet, power it up.
3. In the router, give the **Pi** and the **Duet** fixed addresses (a "DHCP reservation").
   The examples below use `192.168.1.40` for the Pi and `192.168.1.50` for the Duet.

### 2. Copy this folder to the Pi
From the PC, in the folder that contains `RPI_Software_ADAM` (replace `team` with the
username you chose in Imager):
```
scp -r RPI_Software_ADAM team@192.168.1.40:~/
```
(or copy it with a USB stick into the home folder). Keep the folder name free of spaces.

### 3. Tell it where the Duet is
On the Pi, edit `~/RPI_Software_ADAM/hmi.toml`:
```toml
[duet]
host = "192.168.1.50"
password = ""          # only if one was set with M551 in the Duet's config.g
```

### 4. Check the Pi can see the Duet
```
cd ~/RPI_Software_ADAM
python3 duet.py
```
It should print a line per second like `idle  X0.000 Y0.000 Z0.000 U0.000 V0.000 W0.000`.
Check that **all six axes (X Y Z U V W)** appear. Ctrl+C to stop.

### 5. Install
```
bash setup_pi.sh
sudo reboot
```
After the reboot the progress screen opens by itself. `setup_pi.sh`:
- installs the server as a service (`dsif-hmi`) that starts at boot and restarts itself if it stops,
- opens Chromium full screen when the desktop starts (and logs in to the desktop automatically),
- turns off screen blanking, and creates `~/gcodes` for the job files.

`bash setup_pi.sh --dry-run` shows what it would do without changing anything.

---

## Running a job

1. On the PC, generate the toolpath as usual. With G-code output on, the pipeline writes
   `part.nc` **and** `part_job.json` (the map the screen needs) to the output folder.
2. Send them from `Software_ADAM/PythonAPI` (machine addresses are in `machines.toml`;
   set `[raspberry] user` to the Pi's username):
   ```
   python send_gcode.py out\part.nc --to duet
   python send_gcode.py out\part_job.json --to raspberry
   ```
3. Start the job on the Duet. The screen picks it up within a second.

Send both files again whenever you regenerate the toolpath. If only one is updated the
screen says **"Job file mismatch"** instead of showing wrong progress.

## What the screen shows

| Part | Meaning |
|---|---|
| Left | Toolpath from above: orange = formed, grey = to do, bold = contour being formed. Dots: orange = top tool, blue = bottom tool |
| Badge | Forming · Moving to start · Retracting · Finished · Stopped early · Duet offline · No job file · Job file mismatch |
| Tiles | Contour k / N, Z level, planned gap, wall angle, elapsed, time left, point, distance off the planned path |
| Hands | Progress by planned machining time. Touch + glow = finished. Grey = stopped or offline |
| Bottom line | Turns **amber** if the tools are > 1 mm off the planned path, **red** if the Duet or the server stops answering |

"Time left" starts from the planned feed rates and adjusts to the machine's real speed
after the first ~30 s of forming.

## Tabs

`Progress | Duet controls | Camera | Websites` along the top. The status line at the
bottom (amber = off path, red = offline) shows on every tab, and the Progress tab label
shows the % done.

| Tab | Shows | Set in `hmi.toml` |
|---|---|---|
| Progress | the screen described above | |
| Duet controls | Duet Web Control: status, jog, pause, cancel, files | `[duet] host` (or `[tabs] duet_url`) |
| Camera | a live camera picture | `[camera] url` |
| Websites | one button per site, the chosen site underneath | `[[sites]]` blocks |

- **Duet controls puts the full machine controls on the touchscreen.** The hardwired
  E-stop is still the emergency stop.
- Camera and Websites return to Progress after 5 minutes untouched (`[tabs] return_after_s`,
  0 = never). Duet controls never switches by itself.
- Some websites (Google, most logins) refuse to be shown inside another page. The tab
  then says so and shows the address to open on a laptop instead.
- The camera stream is only fetched while the Camera tab is open.

### USB webcam on the Pi
Plug the webcam into the Pi, then on the Pi:
```
sudo apt install ustreamer
ls /dev/video*                       # the webcam is usually /dev/video0
ustreamer --device=/dev/video0 --host=0.0.0.0 --port=8082 --resolution=1280x720
```
Open `http://dsifpi.local:8082/stream` on a laptop to check the picture (Ctrl+C stops it).
To start it at every boot, create `/etc/systemd/system/webcam.service` (with `sudo nano`):
```
[Unit]
Description=USB webcam stream for the DSIF HMI
After=network.target

[Service]
ExecStart=/usr/bin/ustreamer --device=/dev/video0 --host=0.0.0.0 --port=8082 --resolution=1280x720
Restart=always
RestartSec=3

[Install]
WantedBy=multi-user.target
```
then `sudo systemctl enable --now webcam`, and in `hmi.toml`:
```toml
[camera]
url = "http://localhost:8082/stream"
```
A network (IP) camera works too: put its MJPEG stream address in `url` (or its own web
page with `type = "page"`).

## Position logs

Each job writes `~/RPI_Software_ADAM/logs/<part>_<date-time>.csv`: time, phase, point,
the six live axis positions, the planned tool tips and the deviation, about 4 rows per
second. Copy them to the PC for planned-vs-actual analysis:
```
scp "team@192.168.1.40:~/RPI_Software_ADAM/logs/*.csv" .
```

## Updating the code
Copy the new files over the old folder (your `hmi.toml` edits are lost if you copy it
too, so leave it out or re-edit it), then:
```
sudo systemctl restart dsif-hmi
```
Reload the screen by rebooting, or from a laptop just refresh the page.

---

## Settings (`hmi.toml`)

| Section | Setting | Default | |
|---|---|---|---|
| `[duet]` | `host`, `password` | empty | Duet address / M551 password |
| | `poll_interval` | 0.25 | seconds between status requests |
| | `timeout` | 2.0 | seconds before the Duet counts as offline |
| `[jobs]` | `folder` | `~/gcodes` | where the `_job.json` files are |
| | `window` | 128 | how many points the tools may lag the Duet's file position |
| | `off_path_mm` | 1.0 | amber warning above this distance from the planned path |
| `[server]` | `host`, `port` | `0.0.0.0`, 8080 | `127.0.0.1` = only the Pi's own screen |
| `[log]` | `enabled`, `folder` | true, `logs` | position logs |
| `[controls]` | `enabled` | false | machine commands from the screen, not implemented yet (see below) |
| `[tabs]` | `duet_url` | empty | Duet tab address; empty = `http://<[duet] host>` |
| | `return_after_s` | 300 | Camera/Websites back to Progress after this long untouched (0 = never) |
| `[camera]` | `url`, `type` | empty, `image` | camera stream address; `page` for a camera's web page |
| `[[sites]]` | `name`, `url` | none | one block per Websites button |

After changing settings: `sudo systemctl restart dsif-hmi`.

## Troubleshooting

| Problem | What to do |
|---|---|
| Badge says **Duet offline** | Check the Duet's address in `hmi.toml` and the cables; `python3 duet.py` shows the exact error. "No free sessions": close Duet Web Control tabs on the Duet |
| **No job file** | `part_job.json` is not in `~/gcodes` on the Pi; send it (step 2 above) |
| **Job file mismatch** | The `.nc` on the Duet and the job file come from different runs; send both again |
| Bottom line: **Lost connection to the HMI server** | The server stopped: `journalctl -u dsif-hmi -n 50` shows why; `sudo systemctl restart dsif-hmi` |
| Screen stays on the desktop | `chromium` missing (`sudo apt install chromium`), or run `~/RPI_Software_ADAM/kiosk.sh` by hand to see the error |
| Picture the wrong size / cut off | Most 1024×600 screens are detected automatically. If not, add ` video=HDMI-A-1:1024x600@60` to the end of the single line in `/boot/firmware/cmdline.txt` and reboot |
| "bad interpreter" / `\r` errors | Files went through Windows line-ending conversion: `sed -i 's/\r$//' *.sh` |
| Leave full screen | Plug in a keyboard and press Alt+F4, or from SSH: `pkill chromium` |
| Remove everything | `bash setup_pi.sh --uninstall` |

## Trying it without the machine
`fake_duet.py` pretends to be a Duet running a real `.nc` file (on the PC or the Pi):
```
python fake_duet.py ..\Software_ADAM\test_parts\AMPL_Test_Sheet1_DSIF\AMPL_Test_Sheet1.nc --speed 20 --start-at 90
python server.py --duet 127.0.0.1:8081 --jobs ..\Software_ADAM\test_parts\AMPL_Test_Sheet1_DSIF
```
then open http://localhost:8080. Tests: `python -m pytest tests` (needs pytest; PC only).

## Adding pause / resume later
The server has a switched-off command hook (`/api/command`). To add pause/resume with the
tools staying clamped on the sheet (empty `pause.g` / `resume.g` on the Duet), all of
these are needed: `DuetClient.send_code()` in `duet.py`, the `COMMANDS` table in
`server.py`, buttons on the page, and `[controls] enabled = true`. Details are in the
comment at the top of `server.py`.

## Files

| File | |
|---|---|
| `server.py` | the web server: polls the Duet, tracks progress, serves the page, writes logs |
| `progress.py` | works out point / contour / phase / time left from the Duet status and the job file |
| `duet.py` | read-only Duet client; `python3 duet.py` prints the live status |
| `config.py`, `hmi.toml` | settings |
| `web/` | the page (`index.html`, `hmi.css`, `hmi.js`) |
| `kiosk.sh`, `setup_pi.sh` | full-screen browser and one-time setup |
| `fake_duet.py`, `tests/` | testing without hardware |
