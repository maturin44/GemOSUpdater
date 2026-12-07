# GemOSUpdater Agent Guidelines

- Run the unit tests before committing changes to `gem-update.py`:
  ```bash
  python3 -m unittest -v test_gem_update.py
  ```
- Releases of `GemOSUpdater.exe` are built on Windows via PyInstaller in `.github/workflows/release.yml` automatically whenever `gem-update.py` (or the workflow itself) is updated on `main`, and can also be triggered manually with `workflow_dispatch`.
- Do not build a Linux binary with PyInstaller and rename it to `.exe`—`GemOSUpdater.exe` must be compiled on Windows.
