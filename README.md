**GitHub Description:**
Point-and-click desktop updater for Game Bub FPGA cores. Place it on your microSD card root to browse, install, update, and remove cores from cores.gamebub.net.

**GitHub Topics:**
`gamebub` `fpga` `retrogaming` `python` `tkinter` `core-updater`

---

# Game Bub Core Updater v1.2

A simple, point-and-click desktop utility for managing **Game Bub** FPGA cores directly on your microSD card. It fetches the latest core directory from [cores.gamebub.net](https://cores.gamebub.net/), compares installed versions and update dates, and automatically downloads, extracts, and organizes cores into your `/cores` folder.

---

## Features

- **Point-and-Click Interface:** Browse readable core cards with descriptions, version info, and last-updated dates—no command line required.
- **Smart Update Detection:** Checks installed `core.json` metadata and local state to flag cores with newer versions or release dates.
- **One-Click Filtering & Selection:** Filter by **All**, **Update Ready**, **Not Installed**, or **Up to Date**, search by name/author/description, or click **Select All Updates**.
- **Automatic Extraction & Cleanup:** Downloads core archives, locates and keeps only the validated core folder (prioritizing `cores/` and requiring at least `.bit` and `.json` files alongside any bundled BIOS/data files) into `./cores/<CoreId>/` while discarding unrelated source code, docs, or extra files, and lets you remove unwanted cores with confirmation.
- **Multi-Profile Selection with README Guidance:** When an archive includes multiple valid profiles for the same core (for example, stock vs. custom firmware variants), the updater automatically displays the archive's `README` and prompts you to choose which profile to install.
- **Zero External Dependencies:** Built using Python's standard library (`tkinter`, `urllib`, `zipfile`, `tarfile`), available both as a standalone `.exe` and a single `.py` script.

---

## Screenshot
<img width="915" height="708" alt="image" src="https://github.com/user-attachments/assets/f9ba0bb0-7fc6-4f4e-9985-0fb0b997a368" />

---

## Quick Start (End Users)

1. Download **`GemOSUpdater.exe`** from the [Releases](../../releases) page.
2. Place **`GemOSUpdater.exe`** in the **root directory** of your Game Bub microSD card (right alongside your `cores` folder):

   ```text
   SD_CARD_ROOT/
   ├── GemOSUpdater.exe
   ├── cores/
   │   ├── Author.CoreOne/
   │   └── Author.CoreTwo/
   └── .gamebub_cores_state.json   # Created automatically after first install/update
   ```

   > **Important:** Keep `GemOSUpdater.exe` in the SD card root—it resolves `./cores/` relative to its own location.

3. Double-click **`GemOSUpdater.exe`**.
4. Click any core card (or **Select All Updates**) to mark the cores you want, then click **Install / Update Selected** or **Remove Selected**.
5. Safely eject your microSD card before inserting it back into your Game Bub.

---

## Running from Source / Building the Executable

If you prefer running the Python script directly or building the `.exe` yourself:

### Run with Python (3.10+)

Place `gem-update.py` in your SD card root and run:

```bash
python gem-update.py
```

For headless/CLI auto-updates of already-installed cores:

```bash
python gem-update.py --update-all
```

### Build Standalone Windows `.exe` with PyInstaller

```bash
pip install pyinstaller
pyinstaller --noconfirm --onefile --windowed --name GemOSUpdater gem-update.py
```

The compiled executable will be generated at `dist/GemOSUpdater.exe`.

> **Automated Releases:** Pushing changes to `gem-update.py` on `main` automatically runs unit tests, builds `GemOSUpdater.exe` on Windows via GitHub Actions (`.github/workflows/release.yml`), commits the updated `GemOSUpdater.exe` to the repository root, and publishes a new [GitHub Release](../../releases) with both `GemOSUpdater.exe` and `gem-update.py` attached.

---

## Notes

- **BIOS & ROM Files:** Individual FPGA cores may require specific BIOS files or ROM formats to run—refer to each core's documentation on [cores.gamebub.net](https://cores.gamebub.net/).
- **SmartScreen / Antivirus Notice:** Because `GemOSUpdater.exe` is packaged with PyInstaller, Windows SmartScreen or third-party antivirus software may prompt you on first launch.
