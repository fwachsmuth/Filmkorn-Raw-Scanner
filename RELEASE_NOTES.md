# Filmkorn Raw Scanner 1.4.0

## Long rolls in DaVinci Resolve

Drag the whole scan folder into Resolve. Each part of the roll appears as a separate clip, whether you scanned to a USB drive or a Mac. **Part 01** holds up to 10,000 film frames plus the optional picture of the empty gate. **Part 02** starts at frame 10,001.

The roll and part come first in the filenames, so you can tell the clips apart even in a small thumbnail. For example, `R001-P01_00010000.dng` is followed by `R001-P02_00010001.dng`. Each scanner counts from R001 to R999, then starts again at R001.

**STOP ends the roll.** Pressing SCAN again starts a new one. If the scanner pauses to let the drive or network catch up, it resumes on the same roll automatically.

## Scanning without a film-end sensor

Choose **Settings → Film transport → Film-end sensor → Blank frame detection (experimental)**. The scan stops when the camera sees an empty gate for 50 consecutive frames. The earliest stop is frame 2,501. For a shorter strip, press **STOP** yourself.

Long stretches of clear leader can also trigger a stop. This setting skips the automatic flat-field reference (FFC).

## Filmkorn Decoder 1.1.0

Open **Filmkorn Tools** beside your scans for the [Decoder 1.1.0 installers](https://github.com/fwachsmuth/Filmkorn-Decoder/releases/tag/v1.1.0) for Apple silicon and Windows x64, the bilingual **Read Me.html** and both scanner guides.

Flat-field correction now reduces the effect of dust and scratches in the reference frame across the roll. The updated SDR + HDR project presets open in SDR. **After installing or updating Decoder**, open an empty Resolve project and choose **Workspace → Scripts → Install Filmkorn Presets**.

## Raspberry Pi support

One SD image works on all three boards.

- **Raspberry Pi 4B** now supports 2K and 4K scanning with 1 GB of RAM. We tested both modes on a 2 GB Pi limited to 1 GB. If the drive falls behind, the scanner pauses sooner and resumes when the transfer catches up.
- **Raspberry Pi 5** uses all 12 bits from the HQ Camera for preview, exposure metering and DNG capture. If you see **USB power limited to 600 mA**, try connecting the 27 W supply directly. Opening Preview clears the message.
- **Compute Module 4** supports the HQ Camera on **CAM1**. The update preserves custom camera port selections.

## Other improvements

- If the scanner loses its Ethernet address, it tries to reconnect automatically. The display helps you tell a loose cable from a missing Mac drive, a changed folder, a permissions problem or a full disk.
- New DNGs include the camera model and a unique ID for each frame. The scanner also avoids an extra copy of the RAW frame when writing DNGs.

## Updating

Choose **Settings → Maintenance → Firmware update** and select **v1.4.0**. On a 1 GB Pi 4B or a CM4, reboot once after updating for the new memory or camera settings to take effect.

Already paired with a Mac on 1.3.0? Keep using your existing pairing. If you’re coming from an earlier version, open **Filmkorn Tools → macOS → Pair Filmkorn-Scanner (Mac)** and choose **I** to import your pairing.

For a new SD card, write **filmkorn-raspi-20270102-1.4.0.img.gz** with Raspberry Pi Imager. Leave the file compressed. The matching **.sha256** file lets you check the download.

---

# Filmkorn Raw Scanner 1.3.0

Several scanners can now send scans to one Mac at the same time. Open **Pair Filmkorn-Scanner (Mac)** in **Filmkorn Tools → macOS** to import an existing pairing, add a scanner or test a connection. Give each scanner its own folder. The app is also available on paired drives and in the Mac scan destination.

---

# Filmkorn Raw Scanner 1.2.0

Open **Filmkorn Tools** on the scan drive for the [Filmkorn Decoder 1.0.1 installers](https://github.com/fwachsmuth/Filmkorn-Decoder/releases/tag/v1.0.1) and the English and German **Read Me.html**. The scanner moves its tools from the old **Filmkorn** folder and leaves your own files there.

---

# Filmkorn Raw Scanner — Release Notes v1.1.1

- Open **Filmkorn → macOS** or **Filmkorn → Windows** on the scan drive for Filmkorn Decoder 1.0 and the DNG Tool. The Mac folder also contains the pairing app on unpaired scanners.
- Drives connected after startup now receive the same software and 3D models. When a firmware update includes newer installers, the scanner refreshes the drive copies, even if their timestamps differ.
- The scanner removes the original Resolve project presets and node trees from the drive. Edited copies and personal files stay in place. Use **Workspace → Scripts → Install Filmkorn Presets** in Resolve after installing Decoder.
- New scans use Filmkorn Technical RGB tags. The RAW histogram and clipping display stay live during preview. You can turn off preview white balance without changing the saved DNGs.
- STOP cancels the next film advance and keeps the lamp on for the last exposure.

---

# Filmkorn Raw Scanner — Release Notes v1.0.0

_Released April 26, 2026_

---

## What's New

### DaVinci Resolve Project Presets

Some DaVinci Resolve project settings presets for 18/24 fps and 2K/4K are now bundled with the scanner and automatically placed on the connected USB drive. Import them directly to your Resolve Project Manager to get a solid starting point for color grading your scans — no manual configuration needed.

### Resources and 3D Parts on USB Drive

The community 3D-printable parts and DaVinci Resolve assets are now automatically copied to your USB drive whenever it is connected. This makes them accessible directly from the drive without having to visit the repository or dig into installation directories.

### Pairing App Auto-Update

The pairing app on the USB drive is now automatically kept up to date. If an older version is detected, it is replaced with the current one at pairing time — no manual downloads required.

### Board Revision Detection

The scanner now detects which hardware revision of the controller board is installed and adapts its behavior accordingly. Rev E+ boards correctly handle GPIO5 as the Target Switch, which was previously mislabeled. This also lays the groundwork for transparent support of future board revisions.

---

## Bug Fixes & Reliability Improvements

### FPS Display Accuracy

Fixed a calculation error in the frames-per-second readout on the HUD. The displayed value now correctly reflects the actual scanning rate.

### Hostname Cleanup on Unpairing

Fixed an issue where stale hostname entries could remain after unpairing the scanner, which could cause confusing behavior on subsequent pairing attempts.

---

# Filmkorn Raw Scanner — Release Notes v0.9.9

_Released March 8, 2026_

---

## What's New

### More Languages

The scanner UI is now also available in **French**, **Spanish**, and **Italian** — in addition to the existing English and German. The language can be selected from the Settings menu (long press on STOP button)

### Flexible Film End Sensor configurations

The film-end sensor can now be configured to match your hardware. A new **Film End Sensor** setting in the Settings menu offers three modes:

- **Normal** — the default, for standard active-low sensors, as the one coming with the controller
- **Inverted** — for sensors that signal the opposite polarity (like some fork sensors)
- **None** — disables end-of-film detection entirely, useful when no sensor is installed. You need to stop the projector manually once the scan is complete, otherwise your hard drive will fill up quickly with blank frames!

### Pairing Menu Timeout

The Bluetooth pairing screen now exits automatically after a timeout instead of waiting indefinitely. If no device pairs within the window, the scanner returns to the main menu on its own — no more getting stuck on the pairing screen after an accidental button press.

### Scan-Idle Watchdog

A new watchdog monitors for situations where the scanner appears to be running but no frames are advancing — typically caused by a rare I²C communication jam between the Raspberry Pi and the scan controller. When detected, the scanner now recovers automatically instead of hanging silently mid-roll.

---

## Bug Fixes & Reliability Improvements

### Firmware Update Menu Exit

Fixed a bug where the firmware update submenu could not be exited cleanly, leaving the scanner unresponsive until restarted.

### Settings Menu Polish

Labels, layout, and spacing across all settings screens have been cleaned up and made consistent. The menus now look and feel uniform regardless of which language is selected.

---

# Filmkorn Raw Scanner — Release Notes v0.9.8

_Released March 6, 2026_

---

## What's New

### Motor Calibration

The scanner can now calibrate itself to your specific projector motor. Open the **Settings menu** and choose **Calibrate Motor** — the scanner will run through its speed range once and find the exact minimum power level needed to keep film transport always going reliably.

### Adjustable Capture Latency

A new **Capture Latency** setting in the Settings menu lets you tune how many camera-frames (not film frames!) are discarded after the motor stops before the image is captured. The default (1 frame) works well for most setups, but you can dial it up if you're occasionally getting slightly blurry, jello- or motion-affected frames, or dial it down if you want maximum speed. Note that a _slower_ (mid-range) stepping speed is often beneficial for the film to settle quickly after tranport, then potentially allowing a lower cpature latency, scanning effectively slightly faster. :) 

### Settings Survive Re-imaging

All your settings — pairing configuration, Wi-Fi networks, language, capture latency, and motor calibration — are now automatically backed up to the scan controller itself. If you ever need to re-flash the Raspberry Pi, your settings are restored from the controller without you having to reconfigure anything.

### Community 3D-Printable Parts

A new [`3d-parts/`](3d-parts/) folder has been added to the repository, containing printable STL files contributed by the community:

- **Noris lens adapters** (M37 and M40.5 threads) — lets you mount enlarger lenses on a Noris projector without modifying the original lens; contributed by Sebastian
- **Parametric motor shaft sensor holder** (includes Fusion 360 source) — adjustable arm length and spacer; contributed by Sandro
- **Film end sensor holder and reflector** — makes mounting the end-of-film detector much easier


---

## Bug Fixes & Reliability Improvements

### Frame Capture Reliability
The core capture logic was significantly overhauled. The scanner now uses the camera's internal sensor  timestamps to guarantee frames are pulled from the buffer in the correct order, and actively discards any stale frames that accumulated while the motor was running. This fixes rare cases where an out-of-order or motion-blurred frame could slip through during long scans.

### Settings Menu Was Sometimes Unreachable
Fixed a communication issue between the Raspberry Pi and the scan controller that could make the Settings menu unresponsive. 

### OTA Updater Permission Fix
Fixed a (final?) bug in the over-the-air update mechanism that caused incorrect file permissions after an update, which could prevent subsequent updates from working. This is more complicated than I anticipated :)

### Disk-Full Handling
Fixed a race condition where filling up the disk mid-scan could cause the scanner to hang rather than stopping cleanly.

### Update Check Fix
Fixed an issue where the version update check could fail silently on systems using developer keys.

### First Frame preserved
Occasionally, the first scanned frame was dropped. Now no more!