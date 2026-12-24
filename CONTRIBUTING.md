# Contributing

The project has three editing targets: 
* code that runs on the **host Mac** (`host-computer/`) (optional)
* code that runs on the **Raspberry Pi** (`raspi/`)
* code that runs on the Arduino-like micro controller board (`scan-controller/`). 

Changes flow through Git — push from the host, pull on the Raspi. Arduino firmware changes additionally require a compile and flash step directly on the Raspi.

## Recommended Editor: VS Code 

It let's you edit python, shell scripts as well as C code easily and comfortable, and has a built-in terminal to control the raspi or watch its logs. For Raspi control,
* `ssh "pi@$FILMKORN_SCANNER_HOST"` after the setup below
* `cd Filmkorn-Raw-Scanner` to enter the repo
* use a 2nd terminal with `journalctl -u filmkorn-scanner.service -f` to keep the raspi service logs in view.

## Prerequisites

Pair or import the scanner on the Mac first. Find its full hostname in `~/.ssh/config` and check the last six characters of the ID against the scanner display. Set the hostname in the terminal you use for the dev key or SD image scripts. Replace this example with your scanner's name.

```bash
export FILMKORN_SCANNER_HOST=filmkorn-scanner-0123456789abcdef.local
```

You also need a personal dev SSH key at `~/.ssh/id_filmkorn-scanner-dev_ed25519` on the host. This key is separate from the per-installation pairing key and is what authenticates you to GitHub from the Raspi. 

## One-Time Dev Setup: `install-dev-key.sh`

Run this once on the **host Mac** to bootstrap Git write access on the Raspi:

```bash
./host-computer/helper/dev/install-dev-key.sh
```

It copies your dev key to the Raspi, fixes permissions, seeds GitHub's host key into the Raspi's `known_hosts`, and then automatically calls `raspi/dev/enable-git-write.sh` on the Raspi, which:

- Switches the Git remote to the SSH URL (`git@github.com:fwachsmuth/Filmkorn-Raw-Scanner.git`)
- Configures `git user.email` and `git user.name` if not already set
- Adds a `github.com` block to `~/.ssh/config` that points at the dev key
- Verifies the GitHub SSH connection works

You can also run `raspi/dev/enable-git-write.sh` directly on the Raspi if you ever need to re-apply it.

## Check OTA compatibility

Before pushing, add an `OTA:` line to the commit message or pull request description. Explain how an existing scanner gets the change, how you tested it and whether it needs a reboot. If the change only affects a new SD card, explain why. GitHub warns when this note is missing and runs the tests either way.

Run `host-computer/helper/dev/test-ota.sh` with Docker running, the release tags available locally and NumPy and Pillow installed for Python 3. It tests the managed updater and rollback, builds a disposable SD image and runs the updaters from 1.0.0, 1.1.1 and 1.2.0 against the new installation scripts. It simulates the Pi hardware and service manager. Check changes that depend on the camera, controller or boot process on a real scanner before tagging a release.

The scanner starts with its installed updater. Older versions call the new release's hooks and `raspi/systemd/install_services.sh` after checkout. Put migrations where those versions can reach them. Check that running them twice preserves user settings. For example, new images and upgrades share `raspi/ota-updating/boot_settings.py`. On an existing card it backs up `/boot/firmware/cmdline.txt` under `/var/lib/filmkorn/boot/` before changing the status display for the next boot.

## Announce a scanner update

Pushing `v1.4.0` makes it available under **Settings → Maintenance → Firmware update**. To announce it later, add an annotated tag to the same commit. Write one or two short sentences for the scanner display.

```bash
git tag -a notify-v1.4.0 'v1.4.0^{commit}' -m 'Wi-Fi reconnects faster after the scanner wakes up.'
git push --no-follow-tags origin refs/tags/notify-v1.4.0
```

For translations, use one line per language in the tag message. Start each line with `en:`, `de:`, `es:`, `fr:` or `it:`. The scanner uses English when a translation is missing. A plain message works in every language.

Starting with v1.3.0, scanners check once a day while idle. They show the latest announced stable release if it’s newer than the installed version. Opening **Firmware update** clears the idle notice for that version. The notes stay in **Maintenance**. Removing the announcement tag withdraws the notice at the next successful check.

## Editing `raspi/` Code

1. Edit files locally under `raspi/`
2. `git push origin master`
3. On the Raspi: `git -C ~/Filmkorn-Raw-Scanner pull`

Changes to `scanner.py` and helper scripts take effect on the next scanner service restart:

```bash
sudo systemctl restart filmkorn-scanner.service
```

 If you create/install/alter Systemd service definitions in `raspi/systemd/`, that additionally requires running `raspi/systemd/install_services.sh` after pulling to deploy them.

## Editing Arduino Firmware

Commit and push the source on the Mac. On the idle Pi, check out the same branch and pull it. Replace `master` below with the branch you are using.

```bash
cd ~/Filmkorn-Raw-Scanner
git pull --ff-only
raspi/dev/ino-update.sh master --flash
```

The helper builds and verifies the firmware. A failed flash leaves the scanner service stopped for recovery. Use `--build` for compilation alone. To commit and push just the two HEX files, run `raspi/dev/ino-update.sh master --publish` separately. Pull the resulting commit on the Mac.
