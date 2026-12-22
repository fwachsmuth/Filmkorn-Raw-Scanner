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
