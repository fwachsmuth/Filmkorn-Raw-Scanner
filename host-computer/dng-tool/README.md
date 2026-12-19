# Filmkorn DNG Tool

Scanned with Filmkorn Raw Scanner firmware 1.0.0 or earlier? This tool corrects the DNG color tags without changing the RAW picture data.

Open the [Filmkorn DNG Tool](../helper/tools/Filmkorn%20DNG%20Tool/) folder on your scan drive and choose the app for your computer.

- **Mac** · Apple silicon, macOS 14 or later
- **Windows** · x64 for most PCs, ARM64 for Windows on ARM, x86 for 32-bit Windows

Close other apps using the scans, drag the scan folder into the window and follow the prompts. Keep the drive connected until the tool finishes.

## Build

- **Mac** · `tools/build_dng_app.sh` with Xcode Command Line Tools
- **Windows** · `tools\build_dng_windows.cmd` from a Visual Studio Developer Command Prompt
