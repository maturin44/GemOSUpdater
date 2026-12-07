# GemOSUpdater Agent Guidelines

- `__version__` in `gem-update.py` is the single source of truth for the updater version (GUI title/header, `--version`, `USER_AGENT`, and GitHub Release tag `v<__version__>`). Bump `__version__` when cutting a new release.
- Run the unit tests before committing changes to `gem-update.py`:
  ```bash
  python3 -m unittest -v test_gem_update.py
  ```
- Whenever `gem-update.py` (or `.github/workflows/release.yml`) is updated on `main`, `.github/workflows/release.yml` automatically builds `GemOSUpdater.exe` on Windows via PyInstaller, commits the updated `GemOSUpdater.exe` to the repository root, and publishes a new GitHub Release (`v<__version__>`) with both `GemOSUpdater.exe` and `gem-update.py` attached (and can also be triggered manually with `workflow_dispatch`).
- Do not build a Linux binary with PyInstaller and rename it to `.exe`—`GemOSUpdater.exe` must be compiled on Windows.
