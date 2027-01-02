# Filmkorn Raw-Scanner
## An affordable 12‑Bit 4K Motion Picture Film Scanner

Another DIY film scanner?  
Yes, but this one is different: the Filmkorn Raw Scanner is an open‑source project that enables digitizing small‑gauge films at breathtaking quality for a very low price. The project began in 2020 after a bet on the German [Filmvorführerforum](https://www.filmvorfuehrer.de/topic/31851-challenge-framescanner-f%C3%BCr-350%E2%82%AC-bauen/), when the infamous but similarly priced “Wolverine” film scanner from China (aka Somikon, aka Winait, aka Kodak, aka Hammacher‑Schlemmer) turned out to be an irredeemable film‑scratching disaster: Is it even possible to build a truly high‑quality scanner for under €500?

Yes, it is. Now anyone can build a scanner that digitizes their films gently and in fantastic quality.

## Introduction Video
[![Filmkorn Raw Scanner – demo video](https://img.youtube.com/vi/_LFE7quf9N0/0.jpg)](https://www.youtube.com/watch?v=_LFE7quf9N0)

*(Click to play on Youtube)*

## Getting started

The [scanner image](https://github.com/fwachsmuth/Filmkorn-Raw-Scanner/releases/latest) works on Raspberry Pi 4B (including 1 GB), Raspberry Pi 5 and Compute Module 4. On a CM4 carrier, connect the HQ Camera to CAM1. For setup and your first reel, see the [English user guide](host-computer/helper/tools/guides/Filmkorn%20Scanner%201.4.0%20-%20User%20Guide.pdf) or the [German Bedienungsanleitung](host-computer/helper/tools/guides/Filmkorn%20Scanner%201.4.0%20-%20Bedienungsanleitung.pdf).

## Software on the scan drive

Open **Filmkorn Tools → Read Me.html** for the Decoder guide in English or German. The **macOS** and **Windows** folders contain the [Filmkorn Decoder 1.1.0 installers](https://github.com/fwachsmuth/Filmkorn-Decoder/releases/tag/v1.1.0) and DNG Tool. The scanner refreshes these files when you connect the drive. The 3D models are in **3D-printable Parts**.

After installing or updating Decoder, open an empty Resolve project and choose **Workspace → Scripts → Install Filmkorn Presets**. Drag the whole scan folder into Resolve. Each part becomes a clip of up to 10,000 film frames. The roll and part numbers appear at the start of each filename.

## Scan straight to a Mac

Connect the Mac and scanners by Ethernet. For more than one scanner, use a switch. Open **Filmkorn Tools → macOS → Pair Filmkorn-Scanner (Mac)** and choose a different folder for each scanner. If this Mac still receives scans through a pairing you set up before 1.3, choose **Import a pairing from before 1.3** for that scanner. [Pairing and troubleshooting](host-computer/helper/OVERVIEW.txt)

## Filmkorn DNG Tool

Scanned with firmware 1.0.0 or earlier? Use the [DNG Tool](host-computer/dng-tool/) to correct the color tags before importing your scans into DaVinci Resolve.

[Mac (Apple silicon, ZIP)](https://github.com/fwachsmuth/Filmkorn-Raw-Scanner/releases/download/dng-tool-v0.1.2/Filmkorn-DNG-Tool-macOS.zip) · [Windows x64](https://github.com/fwachsmuth/Filmkorn-Raw-Scanner/releases/download/dng-tool-v0.1.2/Filmkorn-DNG-Tool-Windows-x64.exe) · [Windows ARM64](https://github.com/fwachsmuth/Filmkorn-Raw-Scanner/releases/download/dng-tool-v0.1.2/Filmkorn-DNG-Tool-Windows-ARM64.exe) · [Windows x86](https://github.com/fwachsmuth/Filmkorn-Raw-Scanner/releases/download/dng-tool-v0.1.2/Filmkorn-DNG-Tool-Windows-x86.exe)

## Links
- You find extensive documentation on the [Project Wiki](https://github.com/fwachsmuth/Filmkorn-Raw-Scanner/wiki) (English and German)
- [Example Demo Video](https://www.youtube.com/watch?v=y674Rku_erA) (compressed, since Youtube)
- [Shop 🛒](https://lectronz.com/a/PGcJh6Vl) to get a ready-made and populated Controller PCB and optionally some special accessories
- [Latest Raspberry Pi image](https://github.com/fwachsmuth/Filmkorn-Raw-Scanner/releases/latest)
- Got your Scanner? [Getting Started](https://github.com/fwachsmuth/Filmkorn-Raw-Scanner/wiki/3.-User-Guide-EN)

**Special offer: Send me detailed photos and a description of converting another projector (Bauer, Eumig, whatever) for publication on this page, and I’ll refund the cost of the Scan‑Controller on request!**
