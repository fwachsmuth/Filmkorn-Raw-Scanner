# Architecture

## System Roles

### Raspberry Pi — Camera and Brain

The Raspi is the central coordinator. It runs `scanner.py`, a Python application that:

- Controls the Pi HQ Camera (IMX477) via **picamera2**, capturing 12-bit DNG raw frames at up to 4K (4056×3040) or 2K (2028×1520).
- Drives an **HDMI overlay UI** (PIL/ImageDraw rendered to DRM framebuffer via tty1) for live preview and status display.
- Communicates with the Controller PCB via **I2C** (bus 1, address 0x2A), and polling it during scanning.
- Manages **file sync**: captured frames land in a RAM disk (`/mnt/ramdisk`), from which lsyncd moves them to the host Mac over Ethernet or to a local USB drive.
- Handles **OTA firmware updates**, SSH pairing, WiFi captive portal for network setup, and sleep/wake power management.

**Auto WB in Preview** defaults to **On**. At 1:1 and during scanning, the Pi applies the camera’s automatic white balance gains only to the HDMI image. Choose **Off** to see the scanner RGB balance when using a gel. The 3× and 6× focus views show a black-and-white image with spot metering and −1 EV exposure compensation. Both white balance settings use the same capture controls, RAW histogram and Technical RGB v1 DNG writer.

**Exposure** follows the knob until you lock it. The 1× preview shows the shutter speed as you adjust it. The badge disappears during scanning. For an automatic setting, stop on clear processed film or a frame with a very bright highlight. With the lamp on at 1×, hold the 💡 button for two seconds. Wait for the padlock next to the shutter speed. A short press still switches the lamp on or off.

Exposure stays fixed during a scan. The Pi saves the confirmed shutter time and knob position in `.exposure_lock`. The lock survives roll changes, sleep, service restarts and power cycles. To return to manual, hold the 💡 button again at 1× or turn the exposure knob. The Pi waits for three consecutive readings at least 10 ADC counts to the same side of the saved position. A factory reset clears the lock.

Automatic exposure measurement uses the full image height. It excludes 18% on the left and 5% on the right, rounded to whole Bayer cells. The Pi averages four neighbouring samples of each Bayer phase and aims for 94% of the usable RAW range in the brightest group. It checks every site for clipping. Two fresh frames must reach the target at the same measured exposure, within 2% of the target or half a sensor line at short exposures. If calibration fails or the film moves during measurement, the scanner returns to manual exposure.

At 1:1, the histogram checks every RAW sample inside the outlined rectangle before scanning. A yellow triangle at the dark end means at least one sample reached the preview’s black level (256 or below). A triangle at the bright end means at least one sample reached 4095. The arrow shows which way to turn the exposure knob. Turn counterclockwise for longer exposure or clockwise for shorter exposure. If both ends clip, the triangles remain and the arrow disappears.

**Empty gate.** Before threading film, switch on the lamp at 1× and wait for the green **FFC ✓** below the shutter speed. With the film sensor reporting **Insert Film**, the Pi starts at 10 ms and unity gain, waits a second for the lamp, then meters the empty gate with the same RAW algorithm used for clear film. It checks a second frame for clipping and keeps that frame in RAM as a Technical RGB DNG. The Pi restores the film exposure even if you interrupt the measurement. The exposure lock stays untouched.

**HDMI layout.** `hdmi_preview.PanelPreview` reads the active DRM mode at each preview start. The camera stays centered at 640 × 480. On a display at least 800 × 480, Settings, status and private screens use the full 800 × 480 panel. Button labels stay 90 pixels apart around the center of the display. The Stop guide is at x = 445 on the wide panel and x = 365 on the smaller layout.

In preview, the left 80 pixels show shutter speed, lock and FFC or the focus zoom. The right 80 pixels show the 128 RAW bins from dark at the bottom to bright at the top. During a scan the left shows frames per second and the right shows the destination and the number of DNG files still in the roll’s RAM folder. The service loop samples filenames once a second. This count has no effect on transfer or capture decisions.

`_render_page` shares the 800 × 480 layout with the browser. A smaller HDMI display or a failed wide overlay uses a local 640 × 480 fallback with a horizontal histogram in preview and an FPS badge during scanning. Use `_show_private_page` for pairing, Wi-Fi credentials and remote access so neither size reaches the browser or its cache.

Only the scanner loop presents panels. The camera callback publishes histogram measurements and never waits for a UI redraw. Picamera2 continues to drive the camera plane. The wide overlay reuses two framebuffers and switches back to Picamera2’s standard overlay when the panel closes.

Changing the film exposure keeps the reference. Changing resolution clears it. The scanner can take another while the gate is empty. When you start a scan, the Pi queues the reference as `00000000.dng` and clears the preview copy. The first film frame is always number 1, even if you skipped the reference. With the film sensor disabled, scans start at frame 1 without a reference.

### Blank frame detection (experimental)

Under **Film transport → Film-end sensor**, choose **Blank frame detection (experimental)** to let the camera detect an empty gate. The Pi saves the fourth option as index 3 and sets the controller’s sensor mode to **None** (2). This disables automatic FFC capture.

The Pi checks the same rectangle it meters for FFC, using the 12-bit RAW buffer already open for DNG encoding. A 2×2 Bayer cell counts once if any of its four samples reaches 4095. More than 75% of the cells must clip for 50 consecutive frames. The earliest stop is frame 2,501, so the first frame worth checking is 2,452. An automatic storage pause or a new part keeps the count. A repeated request for a saved frame adds nothing. Starting a new scan clears the count.

The Pi saves the last frame and sends `CMD_ABORT_SCAN` in place of the next `CMD_READY_FRAME`. The controller turns off the lamp without advancing or ejecting film. Pending files transfer as usual.

For a short hardware test, start `scanner.py` with `--test-film-contents`. This lets the scan stop as early as frame 50 for that process only. The regular service uses the full minimum.

### EEPROM backup

The Pi checks controller firmware before restoring settings. It requests up to 28 bytes at a time with command 80 and polls register 81. A busy reply (`0xF0`) leaves pending scanner commands queued. Each completed reply contains the request tag (`0xE0`–`0xEF`), two offset bytes (high byte first), the data and a CRC-8 over the preceding bytes (polynomial `0x07`, initial value zero). Older Pi software can still read raw data with commands 56 and 58.

The Pi retries a failed chunk up to twice. If the backup still fails validation, it reads the whole image once more before giving up. It leaves the files and backup untouched if both reads fail.

Command 150 writes a chunk with a CRC over the offset and data. The Pi checks the entire backup before and after setting the valid marker. If space runs short, the Pi keeps calibration and scanner settings first. Settings shows a warning if network history or host details did not fit.

Factory reset clears the backup region, pairing, remote link, language, exposure lock, calibration and scanner preferences. It removes Wi-Fi profiles marked as scanner-owned. The Pi verifies the controller defaults before restarting. An interrupted reset resumes on the same board at startup.

The controller backs up `.awb_mode` under EEPROM file ID 5. The old values `0`, `1` and `2` all load as On. Changing the setting saves `3` for Off or `2` for On. Older firmware falls back to Daylight when it reads `3`.

### Settings

Hold **Stop** for two seconds. **Scan destination**, **Auto WB in preview** and **Language** show their saved values. A check mark identifies the saved choice as you move the cursor. **Back** returns to the previous row. **Stop** exits Settings.

- **Film transport** contains the film-end sensor and motor calibration. Remove the film before selecting **Start calibration**. The motor starts at full speed.
- **Maintenance** contains firmware updates, debug log export and factory reset. Both factory reset and motor calibration open with **Cancel** selected.
- **Connections** contains **Pair with Mac**, **Wi-Fi setup** and **Temporary SSH access**.
- **Remote control** is last. Press **Up** once from the first row to reach it.

The controller reports seven main rows. Its group order matches `MENU_GROUPS` in `raspi/scanner.py`. A group transition sends `CMD_MENU_SELECT` with the new page and row. The controller waits for the HDMI acknowledgement before accepting OK. Choice pages retain their parent row. Install the matching controller firmware and Pi code together.

### Temporary SSH access

On a trusted network, open **Settings → Connections → Temporary SSH access** with the scanner buttons. You can sign in as `pi` from any computer with an SSH client. No Mac pairing is required.

The scanner shows its current hostname, network interface, IPv4 address and SSH command on HDMI. It uses Ethernet if available and Wi-Fi otherwise. Run the command shown, for example `ssh -p 2225 pi@192.168.1.42`. If SSH asks you to trust the host, compare the SHA256 fingerprint with the one on the scanner before entering the ten-digit password.

You have two minutes to sign in. The listener accepts one connection. Leaving the screen before you sign in cancels the password. Once you’re connected, the password disappears and you can leave Settings with **Back** or **Stop**. Your shell stays open until you log out or the scanner service stops. Reopen the screen for a new login.

The temporary server binds only to the displayed interface and address. It uses a private password file in RAM. The regular SSH service on port 22 and the Mac pairing command on port 2222 keep their own access rules.

### Browser monitor and remote control

On the scanner, hold **Stop** for two seconds to open Settings. Press **Up** once to reach **Remote control**, then **OK**. Scan the QR code with a phone on the same network and bookmark the page. Press **Back** twice on the scanner to return to the preview or status screen. Only the physical buttons work while the QR code is open.

Anyone with the link can move film. Keep the bookmark private and use a trusted network. HTTP carries the pictures and key in clear text. The Pi stores the key in `~/.config/filmkorn/remote.key` with owner-only permissions. It survives sleep and reboots. The code uses the Wi-Fi address when available and the Ethernet address otherwise. If the address changes, scan the code again.

To revoke the link, open **Remote control → Options** on the scanner. **Create new link** replaces the key and **Turn off remote control** removes it. Factory reset also removes the key. Opening **Remote control** on the scanner turns it on and creates a link if needed.

For a separate read-only link until the next reboot, run these commands on the idle Pi.

```sh
openssl rand -hex 32 | sudo install -o pi -m 600 /dev/stdin /run/filmkorn-monitor.key
sudo systemctl restart filmkorn-scanner
echo "http://filmkorn-scanner-$(python3 ~/Filmkorn-Raw-Scanner/raspi/scanner_identity.py).local:8777/#$(cat /run/filmkorn-monitor.key)"
```

The browser centers the 640 × 480 camera image between the same two 80-pixel margins as the wide HDMI display. The metering rectangle and temporary instructions stay on the image. The Pi copies the preview before drawing the horizontal histogram for smaller displays.

While a viewer is connected, the Pi copies up to five previews per second during setup. During a scan it offers the preview from each saved film frame. Slow viewers skip to the latest frame. HTTP threads encode the camera image as JPEG and the panel as PNG. A change to either image updates only that image in the browser.

The eight buttons follow the order on the PCB. Hold **Stop** for two seconds to open settings. Hold **Lamp** for two seconds at 1× with the lamp on to measure exposure. In settings, the arrow buttons become Back, Up, Down and OK. Start motor calibration, pairing, Wi-Fi setup, firmware updates and factory reset at the scanner.

Tap **Rewind** or **Forward** once to run. Tap the same button again, press **Stop** or use Escape to stop. Stop before changing direction. The highlight shows which button you toggled. The controller stops a remote run if the tab loses focus or it goes one second without a heartbeat. **Scan** continues if the browser disconnects. Use **Stop** or Escape to end it. The physical Stop button works independently of the network.

### Controller PCB — Hardware Interface

The PCB is built around an **ATmega328P** (Pretty much an Arduino Pro Mini at 3.3V and 8 MHz). It owns everything physical:

- **Film transport motor** — Calibration sets the lower end of both speed controls. A missing shaft pulse at startup or a result of 255 leaves the previous setting intact. The Pi rejects 255 when loading or backing up settings. Factory reset clears calibration.
- **Eye sensor** (IR on GPIO2) — The first falling edge brakes the motor. After startup, winding, calibration, an interrupted step or a change of direction, the mark may already be near the sensor. That positioning edge can arrive immediately. It establishes the shaft position and does not set the timing reference. Every step still times out after two seconds.

  The controller measures the time from motor start to the falling edge. A full turn must take at least 10 ms. For consecutive full scan turns within three PWM counts, the controller also rejects intervals below half or at least 1.75 times the previous interval. A suspect step stops the scan without requesting a picture. Check the film position before restarting. Shaft timing alone cannot confirm film travel.
- **Film-end sensor** (GPIO3) — Each time you start forward winding or scanning, the sensor must detect film continuously for 10 seconds before it can trigger a stop. Any gap restarts the timer so the projector keeps running during threading. If the signal never settles, press STOP. Once armed, forward winding stops after 500 ms without film. Reverse winding keeps its 500 ms stop without the initial wait.

  During a scan, three consecutive advances without film start a count of 25 final frames, including the confirming advance. Three consecutive readings with film cancel the count. Film detected at the decision to stop, while waiting for the Pi to acknowledge STOP or between the 15 ejection steps prevents further automatic ejection.
- **Lamp and fan** control (GPIO9, GPIO8).
- **Buttons and potentiometers** (analog pins A0–A3, A6) — navigation buttons, step/continuous speed knobs, exposure pot.
- **Board revision detection** (A7) — voltage divider that identifies PCB revision at runtime.

The Pi polls the controller over I2C. A `CMD_PANEL_EVENT` (83) tells the Pi to read `CMD_PANEL_STATUS` (147), which includes the session, revision, page, row and pending event. The controller retains the event until the Pi confirms the displayed page and row with `CMD_PANEL_ACK` (148). A new selection changes the revision, so a delayed acknowledgement cannot confirm it. Stop can interrupt a pending selection. The camera must be available to display controls and enable motion.

**Sleep and wake.** Press Power to put the scanner to sleep. Any panel button can wake it. Release the button and press again to use it. Holding Scan or Stop through wake cannot start a scan or open Settings.

If you leave preview on, the scanner turns off the lamp and goes to sleep after 15 minutes with the transport stopped. A single step in either direction restarts the timer. After winding, the timer starts when the motor stops.

Power grounds the I²C clock, so the Pi cycles controller power on GPIO16 to enter standby. The controller boots with the motor braked and the lamp and fan off. It waits for all buttons to come up, then remembers a press until the Pi configures it again. The Pi checks panel status every 100 ms while Power is released. Session zero reports `CMD_STANDBY` (84) or `CMD_WAKE` (85). If the controller still has an active session or stops responding for two seconds, the Pi cuts controller power. Power and the private remote can still wake the scanner.

For an empty-gate reference, the Pi also reads `CMD_TRANSPORT_STATUS` (142). Bit 7 of the flags confirms the gate stayed empty with the lamp on and the transport stopped since the previous status read. The controller remembers interruptions even if another command replaces the film notification. A missing or invalid reply cancels the measurement. Older firmware leaves this bit clear, so scans proceed without an automatic reference.

`CMD_TOGGLE_EXPOSURE` (74) carries the current pot reading in bytes 1 and 2, low byte first. During preview, `SET_EXP` and `IDLE` can carry a fresh reading in the same bytes. Byte 3 is 1 for a fresh reading, 2 if the transport also moved, or 0 for an empty `IDLE`. This lets the Pi distinguish a steady turn from noise without changing manual hysteresis or sending extra polls.

### Host Computer — Optional Storage (macOS)

Each scanner sends scans to one Mac. A Mac can receive scans from several scanners at once. The Mac app only runs during setup and management.

- Avahi advertises `_filmkorn._tcp` on Ethernet. The Bonjour hostname is `filmkorn-scanner-<16-digit Pi serial>.local`. The Mac identifies each scanner by its full serial number. Pairing, renaming and Test connection copy the friendly name to the scanner. The private HDMI page shows the name, the last six digits of the serial and a large six-digit pairing code.
- The Mac requires matching service and IPv4 records on a directly routed Ethernet port or wired Internet Sharing bridge. It binds SSH to that interface. The Pi verifies the incoming address and return route. Wi-Fi stays available for the monitor.
- `host-computer/helper/scanners.py` opens a locked registry in `~/Library/Application Support/Filmkorn Scanner`. The app and command-line helpers share it. Each scanner has a separate SSH identity and host key file under `~/.ssh/filmkorn-scanner/<id>`. Import checks the old host key, SSH login and both public keys before adopting the scanner's saved destination.
- An idle, unpaired scanner listens on eth0 TCP port 2224 for a request to display a code. The request names the full serial number. The controller must accept the Settings request and confirm the private HDMI page before the Mac receives an acknowledgment. Back or Stop dismisses the page. To open the code manually, choose **Settings → Connections → Pair with Mac**.
- While the pairing page is open, a temporary listener on eth0 port 2223 uses SRP to verify the scanner’s serial and full Ed25519 host key against the displayed code. For an automatic request, the scanner starts its temporary SSH login only after the Mac proves it knows the code. The Mac shows the digits while you type and clears the line when you press Return. It checks any existing pin and gives the code to OpenSSH through a private pipe with strict host key checking. Port 2222 permits only the initial pairing request for up to two minutes. The temporary SSH server uses the scanner’s usual host key and a private copy of the password database in RAM. Existing keys continue to use port 22.
- The app ships with the upstream `srp` and `six` wheels, including their licenses, for offline use on both platforms. The Mac writes a rotating support log to `~/Library/Logs/Filmkorn Scanner/Pairing.log`. It logs events and error types without command lines, key material, codes or paths.
- Pair only trusted devices. The paired Mac can run commands as `pi` on the scanner. The scanner can run commands as your Mac user, including outside the scan folder.
- `raspi/pairing/manage.py` accepts JSON requests over SSH. A temporary Mac key can finish or cancel pairing for ten minutes. The scanner sends a test file over the cable and checks its contents before it commits the destination. If the reply is lost, the app keeps the pending entry for the next attempt. Destination changes reserve both folders until the scanner confirms which one it uses. The Pi issues a one-time ID for each change. The Mac checks that ID against the committed revision. A new change or a successful connection test cancels any earlier request still in transit. Use the updated pairing app and scanner software together to change folders.
- Before requesting a pairing the Mac saves its key and folder choice. The Pi keeps a private journal in `~/.ssh` until the files and services agree. On startup and before SSH accepts logins it checks the Pi serial and SSH host key. Moving a paired card to another Pi blocks transfers and removes the managed login. Reset the pairing on the scanner to use that card again.
- A scan holds a shared file lock through the last transfer and final sync. Pairing changes require exclusive access and no pending files. A roll ID alone does not block a change. The original host and destination files still participate in controller backup. After unpairing, a marker prevents stale EEPROM data from restoring the old destination. A fresh SD image needs new SSH trust even when settings survive.
- Each Pi runs its own lsyncd and rsync over SSH. `ethernet.py` resolves the Mac on eth0 and binds the SSH socket to that port. If the cable fails, transfers wait for Ethernet. A separate rsync updates **Filmkorn Tools** and **3D-printable Parts** without deleting unrelated files.
- If the Mac leaves a switch, the Pi can keep its Ethernet link and IPv6 address after its IPv4 lease expires. `ethernet_recovery.py` checks the link every 15 seconds, including during standby. On an automatic profile with the default DHCP timeout, it retries DHCP by changing the active timeout only. It waits 75 seconds between retries and leaves the saved profile and Wi-Fi alone.
- While the display says **Insert film** or **Ready to scan**, the Pi checks the paired Mac every ten seconds without writing to the drive. The display distinguishes a lost connection, a missing volume, a missing or replaced folder, insufficient space and denied write access. When the destination returns, the Pi verifies the saved identity and tests a temporary write before enabling scans again.

For Wi-Fi setup, connect your phone to the WPA2 network shown on the scanner. Each session has a new network name and password. Open http://192.168.4.1 on that network and select your home Wi-Fi. The setup network closes when you submit your choice, press Back or reach the five-minute limit. Check the scanner display for the result. The scanner checks the new profile’s UUID on wlan0 before retiring a previous Filmkorn profile for the same network. Factory reset leaves older profiles without a Filmkorn ownership marker in place.

Choose USB to scan to a drive mounted at `/mnt/usb`. When the selected destination is unavailable, the Pi keeps checking it while Settings stays accessible. The Pi enables scanning only after the transfer service starts and the selected destination still matches. The mount helper checks the unmounted filesystem without repairing it. If the check fails, inspect the drive on a computer. A second drive cannot replace the mounted drive. On removal the helper verifies which disk owns the mount.

### Scan folders and retries

During lamp warmup the Pi reserves the roll directory on the destination. If `2026-12-22 at 14_32_05 @4K` already exists, it tries `2026-12-22 at 14_32_05 (2) @4K`, then `(3)` and so on. The Pi and destination store the same UUID in a hidden `.filmkorn-roll` file. An existing folder without an ID belongs to an earlier scan and stays untouched.

The Pi records the USB filesystem UUID or the Mac volume UUID and scan folder ID with the roll in RAM. The receiver checks the destination on every batch. Existing Mac pairings learn the destination identity on the first successful connection test or scan reservation. If you replace that drive or folder, select it again in the pairing app.

The Pi queues eight-digit DNG filenames in one flat RAM folder per scan. On USB and on the Mac, each roll has a **Part 01** folder for film frames 1 through 10,000 and the optional frame zero. **Part 02** starts at 10,001. The Pi chooses the part from the frame number and ends each transfer batch at the part boundary. A pause or retry keeps the same names.

For example, `Part 01/R001-P01_00010000.dng` is followed by `Part 02/R001-P02_00010001.dng`. The roll and part numbers fit under a small Resolve thumbnail. Each Pi counts from `R001` to `R999`, then starts again at `R001`. When the scanner reserves a roll, it saves the number in `~/.config/filmkorn/last-roll` and in the RAM queue marker. Transfers use the queued number even after a restart.

Two scanners can use the same roll number. The receiver checks the full roll UUID and a separate ID derived from the roll and part for each part folder. Only the batch containing the first frame of a part can create it.

A new scan needs at least 64 MiB free on the destination. Each batch needs space for its files plus 4 MiB. The scanner keeps checking RAM separately.

lsyncd starts `scan_transfer.py` at startup and when the RAM disk changes. The worker sends closed frames in batches. `roll_receiver.py` runs locally for USB or travels with the SSH command to the Mac. It checks the ID, stages the files inside the part folder and publishes each DNG with an exclusive rename. A retry can reuse a frame only if the bytes match. The Pi removes the source files after the receiver confirms the batch.

If the folder or a frame conflicts, the scanner stops and keeps pending frames in RAM. Leave it powered on. Reconnect the original destination or move the conflicting file aside after inspecting both copies. The worker retries after two seconds, doubling the wait up to 30 seconds. The scanner shows the current target and pending file count while the queue drains. Wait for the final sync before starting another roll, changing targets or putting the scanner to sleep. Stop ends the roll. Start always reserves a new folder. If the RAM disk fills, the scanner pauses and carries on with the same roll once there’s enough room. The scanner rejects a pending shot from an earlier session.

---

## systemd Services

| Service | Type | Role |
|---|---|---|
| `filmkorn-ramdisk` | oneshot | Creates and mounts the RAM disk at `/mnt/ramdisk`; must be running before the scanner starts |
| `filmkorn-scanner` | notify | Main Python application — camera, I2C, UI, file routing. Restarts on failure. Requires `filmkorn-ramdisk` |
| `filmkorn-lsyncd` | simple | Runs lsyncd to sync `/mnt/ramdisk/` → host Mac (net) or `/mnt/usb/` (local). Config symlinked via `lsyncd.active.conf` |
| `filmkorn-firstboot` | oneshot | One-time setup on first boot: SSH host key generation, swap config, rootfs expansion |
| `filmkorn-sleep` | oneshot | Triggered by scanner.py to power down non-essential hardware for idle sleep |
| `filmkorn-wake` | oneshot | Triggered on wake to restore hardware state |
| `filmkorn-otp-schedule` | oneshot | Locks any temporary password left by older scanner software before SSH starts |
| `filmkorn-otp-<session>` | transient | Handles either wired Mac pairing or one temporary SSH login |
| `filmkorn-wifi@<session>` | oneshot | Runs Wi-Fi setup and restores wlan0 after cancellation or failure |
| `usb-mount-largest@` | oneshot | Udev-triggered: mounts the largest partition of a plugged-in USB drive to `/mnt/usb` |
| `usb-umount@` | oneshot | Compatibility unit for older installations. Current udev rules use `usb-mount-largest@` and its `ExecStop` on removal. |

### Updates and manual service installation

**Settings → Maintenance → Firmware update** offers only newer versions. The local list, remote list and installer compare numeric versions against release tags on the running commit. An untagged checkout needs a known release before it can update. To return to an older version, write a compatible image to a spare SD card.

The confirmation screen shows the tag, commit and any system download. Back cancels the five-second warning. The scanner checks the transfer queue at confirmation and again before launch. The installer holds the exclusive scan lock, verifies the fetched commit and refuses local changes. It stops the scanner before checkout. The RAM disk stays mounted.

While the scanner service is stopped, the installer shows the current update step on the HDMI console. Older installers first show progress when the new checkout runs `preflight.sh`. During an update restart, the scanner service redraws the last step until the camera takes over. The console uses RGB565 at 800 × 480 or 640 × 480 and falls back to text on other displays.

The programmer reads the connected ATmega328P at each startup. Before a chip erase it saves EEPROM under `/var/lib/filmkorn/controller`, programs EESAVE if needed and reads back the fuse. A failed read or changed EEPROM stops startup. Keep `pending.eep` if recovery is needed.

The scanner reports readiness to systemd after the controller accepts the settings and acknowledges the initial display. With no camera it reports degraded operation and keeps motion disabled. The updater then checks that the scanner and transfer services stay up. On failure the installer restores the previous checkout, firmware and installed service files. If recovery fails, inspect `/var/lib/filmkorn/update/status.json` and the saved files alongside it before another update.

Older updaters first run the new checks in `preflight.sh`, after checkout and before flashing. The older installer still controls rollback. The 1.5.0 test image includes the complete Trixie refresh. A direct jump from an older updater to a package transaction stops here before programming. Missing Wi-Fi dependencies also stop the update. All supported images already include them.

### System packages on the 1.5 branch

The isolated package trial covers only rsync on the original 64-bit Debian 13 image. It stays inactive on the refreshed test image. A firmware release without `raspi/ota-updating/system.json` needs no package server. For a release with that file, the installed updater verifies the SSH-signed Git tag against its existing trust file. The signed commit binds the package list to the selected revision. The installer checks the board, kernel, boot mount, disk space, package database and full inventory. It verifies the local package hash and exact offline APT plan before checkout. A card already at the required inventory skips the package download and second startup.

The scanner must confirm the controller, idle motor, a camera frame and the transfer service before the package step. During this check it accepts no scan, pairing or sleep requests. After stopping both services and checking the queue again, the installer hands the verified files and startup record to `/var/lib/filmkorn/system-update`. This is the end of automatic firmware rollback. Only the local package can be installed from here. A second successful startup and clean package audit are required before the scanner accepts input again.

On reboot, the pending directory blocks normal scanner and transfer startup. `filmkorn-system-update.service` can attempt the same verified release once offline. If recovery fails, leave the card intact, inspect the service journal and `error.json` where available, and boot a compatible recovery card. The inventory fingerprint in `/etc/filmkorn/system-base.json` survives image capture.

---

## Scanning Flow

```mermaid
sequenceDiagram
    participant User
    participant Controller as Controller PCB<br/>(ATmega328P)
    participant Pi as Raspberry Pi<br/>(scanner.py)
    participant Cam as Pi HQ Camera<br/>(picamera2)
    participant Disk as Storage<br/>(RAM disk → host/USB)

    Pi->>Controller: Configure motor minimum and film sensor mode
    Controller->>Pi: Return settings and session identifier
    Pi->>Controller: Arm after verifying settings
    User->>Controller: Press SCAN button
    Controller->>Controller: Enable lamp + fan
    Controller->>Pi: I2C poll → CMD_START_SCAN(n)
    Pi->>Pi: Check roll identifier, exposure and storage
    Pi->>Disk: Reserve scan folder and store roll ID
    opt Empty gate ready
        Pi->>Disk: Write 00000000.dng
    end
    Pi->>Controller: I2C → CMD_READY_FRAME(n)

    loop For each frame
        Controller->>Controller: motorFWD1()<br/>advance film one frame
        Note over Controller: Eye sensor (IR) fires<br/>stopMotorISR() on FALLING edge
        Controller->>Controller: Stop motor<br/>nextPiCmd = CMD_SHOOT_RAW
        Controller->>Pi: I2C poll → CMD_SHOOT_RAW(n)
        Pi->>Cam: Wait for an exposure that started after settling
        Cam->>Pi: Return 12-bit RAW and exposure metadata
        Pi->>Controller: Verify roll, frame and lamp status
        Pi->>Disk: Write DNG to /mnt/ramdisk/
        opt Continue scanning
            Pi->>Controller: I2C → CMD_READY_FRAME(n + 1)
        end
    end

    Note over Disk: lsyncd watches /mnt/ramdisk/<br/>rsync stages one batch within a part on host or USB<br/>Pi releases RAM after publication

    alt Pi detects an empty gate
        Pi->>Controller: CMD_ABORT_SCAN
    else Film-end sensor triggers
        Controller->>Controller: Film-end sensor triggers<br/>stop scanning
        Controller->>Pi: I2C poll → CMD_STOP_SCAN
        Pi->>Controller: CMD_ACK_STOP
    else User stops
        User->>Controller: Press STOP
        Controller->>Pi: I2C poll → CMD_STOP_SCAN
        Pi->>Controller: CMD_ACK_STOP
    end
    Pi->>Pi: Wait for RAM disk to drain<br/>then show idle screen
```

The controller keeps each scan request until the Pi acknowledges it. A repeated
`SHOOT_RAW(n)` after a successful save gets the same `READY_FRAME(n + 1)` again.
Only a matching pending request can start a step. Stop cancels that request.
The Pi polls every 10 ms during a scan and repeats the current READY after three
seconds of continuous IDLE as a fallback.

The frame sequence wraps at 65536 independently of the DNG filename. Scan polls carry CRC-8 over the command and two little-endian sequence bytes. After boot, wake or controller reset, the Pi supplies a random 32-bit identifier with the settings. The controller increments it for each new roll. The Pi checks the identifier and the current exposure knob reading in the status reply. A deliberate exposure lock takes precedence.

READY, STOP acknowledgement, START rejection and active abort carry the roll identifier and CRC-8. Rejection restores the preview lamp. Abort brakes the motor and turns off the lamp. The controller retains STOP until acknowledged, even after the five-second lamp timeout. It stops a scan after 15 seconds without polls or 90 seconds without an advance. Use matching Pi software and firmware.

Low space pauses READY while the Pi continues polling for STOP. The Pi ends the scan if the pause reaches one minute or free space falls below 30 MB. The storage target stays fixed until the scan stops and the last pending file transfers.

### Key timing detail

Before opening a roll, the Pi samples the resolution switch twice, 20 ms apart, and checks the sensor mode and unpacked 12-bit GRBG stream. Each saved request and DNG must match the selected dimensions. The first accepted frame sets the measured shutter for that scan. Later frames must match it at unity analogue gain.

Camera requests for a shot share a 4.5-second deadline, including warmup. Before saving, the Pi checks that the controller still reports the same roll and frame with the lamp on. STOP can finish an already exposed frame while the lamp stays on.

The camera runs continuously with four buffers. A frame delivered after the motor stops may still show moving film. The Pi records the monotonic time when it receives `SHOOT_RAW`. It subtracts the measured exposure duration from `SensorTimestamp` to estimate when the first row started exposing. That row must start at least 20 ms after the command. If the camera keeps returning unusable timestamps or the wrong exposure, the Pi stops the scan without advancing.

The scanner discards five camera frames on the first shot of a scan. For subsequent shots it skips one frame at 4K and none at 2K before checking the exposure start time.

On 64-bit Raspberry Pi systems, the scanner builds a small NEON routine at startup and checks its packed bytes against PiDNG. If the compiler is missing or the check fails, PiDNG keeps its own packer. Both paths finish writing the DNG to the RAM disk before the controller can advance again.

The scanner sets `UniqueCameraModel` to `RaspberryPi imx477` and gives each capture a fresh 16-byte `RawDataUniqueID` before PiDNG calculates the header size. It applies the Technical RGB v1 profile directly to PiDNG’s output buffer.
