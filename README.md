**GitHub Description:**
Point-and-click desktop updater for Game Bub FPGA cores, GemOS RAW box art scraper, and GemOS cheat cache manager. Place it on your microSD card root to manage cores, scrape box art, and cache verified cheats.

**GitHub Topics:**
`gamebub` `gemos` `fpga` `retrogaming` `python` `tkinter` `core-updater` `boxart-scraper` `cheats`

---

# GemOS Updater v1.3.1

A lightweight, point-and-click desktop utility for managing **Game Bub** FPGA cores, scraping **GemOS** box art, and caching **GemOS** cheats directly onto your microSD card.

- **Core Updater Tab:** Fetches the latest core directory from [cores.gamebub.net](https://cores.gamebub.net/), compares installed versions and update dates, and extracts validated core folders into `/cores/<CoreId>/`.
- **Box Art Scraper Tab:** Fast multi-threaded ROM box art scraper that writes native GemOS `GBAR` (140×140 aspect-fit, ARGB1555 `.raw`) files directly into `/art/<system>/<rom>.raw` with rate-limit-free CDN mirrors and an end-of-run recap of any missing art or errors.
- **Cheat Cache Tab:** Hashes ROMs (CRC32) against No-Intro DATs and caches Libretro `.cht` cheat files directly into `/cheats/<system>/<rom>.cht`, matching GemOS v1.2.6's exact on-device format and options.

---

## Features

- **Point-and-Click Core Manager:** Browse readable core cards with descriptions, version info, and last-updated dates; filter by **All**, **Update Ready**, **Not Installed**, **Up to Date**, or **Local Only**; or click **Select All Updates**.
- **BIOS-Safe Clean Core Extraction:** Downloads core archives, keeps only the validated core folder (prioritizing the shallowest `cores/` folder containing `.bit` + `.json` files alongside any bundled data files) into `./cores/<CoreId>/`, and discards source code, docs, or unrelated files. When updating an already-installed core, updates files in-place and removes stale `.bit` bitstreams without deleting the core folder—preserving your existing BIOS files.
- **High-Speed GemOS Box Art Scraper:**
  - **Entire SD Card or Selected Folders:** Scrape your entire microSD card in one click (automatically skipping `/art`, `/cores`, `/cheats`, `/saves`, `/bios`, `/system`, and hidden folders) or pick specific ROM folders.
  - **All 7 GemOS Systems Supported:** **GB** (`.gb`), **GBC** (`.gbc`), **GBA** (`.gba`), **NES** (`.nes`, `.fds`, `.nsf`), **SNES** (`.sfc`, `.smc`), **N64** (`.n64`, `.z64`, `.v64`), and **MegaDrive** (`.md`, `.gen`, and SEGA-header `.bin`).
  - **Exact GemOS `.raw` Format & Shared Indexes:** Encodes images directly to GemOS's `GBAR` 8-byte header + ARGB1555 little-endian pixel format (`140×140` aspect-preserving fit) at `./art/<system>/<rom_stem>.raw`, shares `.index_v2.txt` (Libretro) and `.lb_index_v1.tsv` (LaunchBox) caches so GemOS reuses them on-device, and mirrors GemOS v1.2.6's rate-limit-free prebuilt index + jsDelivr CDN fallbacks.
  - **Dual-Source Smart Matching + Recap:** Uses Libretro Thumbnails first with fuzzy title, subtitle, possessive, ligature, European/regional, and sequel-safe scoring, falls back to LaunchBox Games DB (ROM hacks, homebrews, ModRetro, GB↔GBC cross-checks), and prints a clean recap of missing art and errors when finished.
- **Fast GemOS Cheat Cache:**
  - **All 6 GemOS Cheat Systems:** **GB** (`.gb`), **GBC** (`.gbc`), **GBA** (`.gba`), **NES** (`.nes`), **SNES** (`.sfc`, `.smc`), and **MegaDrive** (`.md`, `.gen`, SEGA-header `.bin`).
  - **CRC32 No-Intro Verification & Shared Caches:** Computes ROM CRC32 hashes (stripping SNES SMC headers and checking headerless NES fallbacks), reads cartridge header revision/region metadata, caches shared `.dat_<sys>.txt` and `.idx2_<sys>.txt` files in `./cheats/`, prefers full merged master `.cht` sets on GB/GBC/SNES/MegaDrive, and saves `.cht` files to `./cheats/<system>/<rom_stem>.cht` (up to 512 cheats per file, also recognizing existing sidecar `.cht` files).
  - **GemOS SNES Option:** Includes GemOS's **Prefer SNES WRAM / full cheat sets (`jeremy.SNES`)** option (uncheck to prefer Game Genie-only sets).
  - **Sequel-Safe Matching & Zero-Interruption Review:** Hard-rejects sequel/year/compilation mismatches (such as `2`, `V3`, `2006`, or `I & II` vs `II`), automatically caches hash-verified exact versions and unambiguous single-version ROMs in parallel, and sets aside any ROM with multiple competing regions or revisions for a clean picker (with manual catalog search) at the end.
- **Standalone Windows `.exe`:** Prebuilt `GemOSUpdater.exe` bundles Python, Tkinter, and Pillow—no installation needed.

---

## Screenshots

### Core Updater
![GemOS Updater v1.3.0 — Core Updater](docs/screenshot-core-updater.png)

### Box Art Scraper
![GemOS Updater v1.3.0 — Box Art Scraper](docs/screenshot-box-art.png)

### Cheat Cache
![GemOS Updater v1.3.0 — Cheat Cache](docs/screenshot-cheat-cache.png)

---

## Quick Start (End Users)

1. Download **`GemOSUpdater.exe`** from the [Releases](../../releases) page.
2. Place **`GemOSUpdater.exe`** in the **root directory** of your Game Bub microSD card:

   ```text
   SD_CARD_ROOT/
   ├── GemOSUpdater.exe
   ├── cores/
   │   ├── Author.CoreOne/
   │   └── Author.CoreTwo/
   ├── art/
   │   └── <gb|gbc|gba|nes|snes|n64|md>/<rom>.raw
   ├── cheats/
   │   └── <gb|gbc|gba|nes|snes|md>/<rom>.cht
   └── .gamebub_cores_state.json   # Created automatically after first install/update
   ```

   > **Tip:** Keeping `GemOSUpdater.exe` in the SD card root lets it auto-detect `./cores/`, `./art/`, and `./cheats/`. Both the **Box Art Scraper** and **Cheat Cache** tabs also let you click **Change SD Root...** to point to any SD card drive.

3. Double-click **`GemOSUpdater.exe`**.
4. Use **Core Updater** to install/update FPGA cores, **Box Art Scraper** to generate GemOS RAW art, or **Cheat Cache** to pre-cache verified `.cht` files.
5. Safely eject your microSD card before inserting it back into your Game Bub.

---

## Running from Source / Building the Executable

### Run with Python (3.10+)

Install Pillow (needed for Box Art Scraper; Core Updater and Cheat Cache work with stdlib only):

```bash
pip install pillow
```

Launch the desktop GUI:

```bash
python gem-update.py
```

Headless/CLI examples:

```bash
# Update all installed cores
python gem-update.py --update-all

# Scrape box art for the entire SD card (uses current directory or --sd-root)
python gem-update.py --scrape-art --sd-root /path/to/sdcard

# Scrape specific ROM folder(s) for selected systems
python gem-update.py --scrape-art /path/to/sdcard/roms/gba /path/to/sdcard/roms/md --sd-root /path/to/sdcard --systems gba,md

# Cache GemOS cheats for the entire SD card (prompts interactively at the end for hash-unresolved multi-candidate ROMs)
python gem-update.py --cache-cheats --sd-root /path/to/sdcard

# Cache cheats for specific folders non-interactively, preferring SNES Game Genie sets
python gem-update.py --cache-cheats /path/to/sdcard/roms/snes --sd-root /path/to/sdcard --systems snes --snes-game-genie --non-interactive
```

### Build Standalone Windows `.exe` with PyInstaller

```bash
pip install pillow pyinstaller
pyinstaller --noconfirm --onefile --windowed --hidden-import PIL.PngImagePlugin --hidden-import PIL.JpegImagePlugin --hidden-import PIL.WebPImagePlugin --name GemOSUpdater gem-update.py
```

The compiled executable will be generated at `dist/GemOSUpdater.exe`.

> **Automated Releases:** Pushing changes to `gem-update.py` on `main` automatically runs unit tests, builds `GemOSUpdater.exe` on Windows via GitHub Actions (`.github/workflows/release.yml`), commits the updated `GemOSUpdater.exe` to the repository root, and publishes a new [GitHub Release](../../releases) with both `GemOSUpdater.exe` and `gem-update.py` attached.

---

## Notes

- **BIOS & ROM Files:** Individual FPGA cores may require specific BIOS files or ROM formats to run—refer to each core's documentation on [cores.gamebub.net](https://cores.gamebub.net/).
- **SmartScreen / Antivirus Notice:** Because `GemOSUpdater.exe` is packaged with PyInstaller, Windows SmartScreen or third-party antivirus software may prompt you on first launch.
