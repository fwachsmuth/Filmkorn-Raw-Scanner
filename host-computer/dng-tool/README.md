# Filmkorn DNG Tool

Scanned with Filmkorn Raw Scanner firmware 1.0.0 or earlier? This tool corrects the DNG color tags without changing the RAW picture data.

Open **Filmkorn Tools → macOS** or **Filmkorn Tools → Windows** on your scan drive or download the app for your computer.

- **Mac** · [Apple silicon, macOS 14 or later](https://github.com/fwachsmuth/Filmkorn-Raw-Scanner/releases/download/dng-tool-v0.1.2/Filmkorn-DNG-Tool-macOS.zip) · Unzip and open the app.
- **Windows** · [x64 for most PCs](https://github.com/fwachsmuth/Filmkorn-Raw-Scanner/releases/download/dng-tool-v0.1.2/Filmkorn-DNG-Tool-Windows-x64.exe) · [ARM64 for Windows on ARM](https://github.com/fwachsmuth/Filmkorn-Raw-Scanner/releases/download/dng-tool-v0.1.2/Filmkorn-DNG-Tool-Windows-ARM64.exe) · [x86 for 32-bit Windows](https://github.com/fwachsmuth/Filmkorn-Raw-Scanner/releases/download/dng-tool-v0.1.2/Filmkorn-DNG-Tool-Windows-x86.exe)

Close other apps using the scans, drag the scan folder into the window and follow the prompts. Keep the drive connected until the tool finishes.

## Build

- **Mac** · `tools/build_dng_app.sh` with Xcode Command Line Tools
- **Windows** · `tools\build_dng_windows.cmd` from a Visual Studio Developer Command Prompt
