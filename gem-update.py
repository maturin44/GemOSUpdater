#!/usr/bin/env python3
"""
Game Bub Core Manager (Point-and-Click GUI & CLI)
Place this script or its built .exe in the root directory of your microSD card.
Manages cores inside ./cores/<CoreId>/ using https://cores.gamebub.net/
"""

from __future__ import annotations

import argparse
import datetime
import html.parser
import io
import json
import os
import re
import shutil
import sys
import tarfile
import threading
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

__version__ = "1.2"

DIRECTORY_URL = "https://cores.gamebub.net/"
USER_AGENT = f"GemOSUpdater/{__version__} (+https://cores.gamebub.net/)"
MAX_DOWNLOAD_BYTES = 128 * 1024 * 1024  # 128 MiB safety cap
ARCHIVE_EXTS = (".zip", ".tar.gz", ".tgz", ".tar", ".tar.bz2", ".tar.xz", ".7z")
_IGNORED_ARCHIVE_DIRS = {"__macosx", ".git"}
_README_TEXT_EXTS = {"", ".txt", ".md", ".markdown", ".rst", ".nfo"}
_MAX_README_BYTES = 64 * 1024  # 64 KiB cap for README guidance display

_CORE_ID_VALID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CORE_ID_FIND_RE = re.compile(r"\b([A-Za-z][A-Za-z0-9_-]*\.[A-Za-z0-9_-]+)\b")
_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_DATE_FULL_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_VERSION_FULL_RE = re.compile(r"v?\d+(?:\.\d+)+(?:[-+][A-Za-z0-9._-]+)?")
_CONTENT_DISP_RE = re.compile(r'filename\*?=(?:UTF-8\'\')?"?([^";\r\n]+)"?', re.IGNORECASE)
_HTML_ARCHIVE_HREF_RE = re.compile(
    r"""href=["']([^"']+(?:\.zip|\.tar\.gz|\.tgz|\.tar\.bz2|\.tar\.xz|\.7z)[^"']*)["']""",
    re.IGNORECASE,
)

if getattr(sys, "frozen", False):
    SCRIPT_DIR = Path(sys.executable).resolve().parent
else:
    SCRIPT_DIR = Path(__file__).resolve().parent

CORES_DIR = SCRIPT_DIR / "cores"
STATE_FILE = SCRIPT_DIR / ".gamebub_cores_state.json"


@dataclass
class RemoteCore:
    core_id: str
    name: str
    author: str
    version: str
    updated_date: str
    description: str
    download_url: str | None = None


@dataclass
class InstalledCore:
    core_id: str
    name: str
    author: str
    version: str
    updated_date: str
    path: Path


@dataclass
class CoreItem:
    remote: RemoteCore | None
    installed: InstalledCore | None
    core_id: str
    name: str
    author: str
    description: str
    installed_ver: str
    remote_ver: str
    updated_date: str
    status: str
    needs_update: bool


class _TableAndLinkParser(html.parser.HTMLParser):
    """Extracts table rows, cell lines/blocks, links, and scripts from HTML."""

    BLOCK_TAGS = {
        "br", "p", "div", "section", "article", "header", "footer",
        "h1", "h2", "h3", "h4", "h5", "h6", "li",
    }

    def __init__(self, base_url: str) -> None:
        super().__init__()
        self.base_url = base_url
        self.in_table = False
        self.in_row = False
        self.in_cell = False
        self.current_cell_parts: list[str] = []
        self.current_cell_links: list[str] = []
        self.current_row: list[dict[str, Any]] = []
        self.rows: list[list[dict[str, Any]]] = []
        self.all_links: list[str] = []
        self.script_texts: list[str] = []
        self._in_script = False

    def _push_line_break(self) -> None:
        if self.in_cell and (not self.current_cell_parts or self.current_cell_parts[-1] != "\n"):
            self.current_cell_parts.append("\n")

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        low_tag = tag.lower()
        attr_map = {k.lower(): (v or "") for k, v in attrs}
        if low_tag == "script":
            self._in_script = True
        elif low_tag == "a" and "href" in attr_map:
            resolved = urllib.parse.urljoin(self.base_url, attr_map["href"])
            self.all_links.append(resolved)
            if self.in_cell:
                self.current_cell_links.append(resolved)
        elif low_tag == "table":
            self.in_table = True
        elif low_tag == "tr" and self.in_table:
            self.in_row = True
            self.current_row = []
        elif low_tag in ("td", "th") and self.in_row:
            self.in_cell = True
            self.current_cell_parts = []
            self.current_cell_links = []
        elif low_tag in self.BLOCK_TAGS and self.in_cell:
            self._push_line_break()

    def handle_endtag(self, tag: str) -> None:
        low_tag = tag.lower()
        if low_tag == "script":
            self._in_script = False
        elif low_tag in self.BLOCK_TAGS and self.in_cell:
            self._push_line_break()
        elif low_tag in ("td", "th") and self.in_cell:
            raw_joined = "".join(self.current_cell_parts)
            lines = [
                " ".join(line.split()).strip()
                for line in raw_joined.splitlines()
            ]
            lines = [ln for ln in lines if ln]
            flat_text = " ".join(lines).strip()
            self.current_row.append({
                "text": flat_text,
                "lines": lines,
                "links": list(self.current_cell_links),
            })
            self.in_cell = False
        elif low_tag == "tr" and self.in_row:
            if any(c["text"] or c["links"] for c in self.current_row):
                self.rows.append(self.current_row)
            self.in_row = False
        elif low_tag == "table":
            self.in_table = False

    def handle_data(self, data: str) -> None:
        if self._in_script and data.strip():
            self.script_texts.append(data)
        if self.in_cell:
            self.current_cell_parts.append(data)


def is_valid_core_id(core_id: str) -> bool:
    """Validates that a core_id is a safe single path segment (no traversal)."""
    if not core_id or ".." in core_id or "/" in core_id or "\\" in core_id:
        return False
    return bool(_CORE_ID_VALID_RE.fullmatch(core_id))


def _split_version(version_str: str) -> tuple[tuple[int, ...], str]:
    """Splits a version string into (numeric_core_tuple, prerelease_tag)."""
    cleaned = (version_str or "").strip().lstrip("vV")
    # Strip build metadata (+...)
    cleaned = cleaned.split("+", 1)[0]
    if "-" in cleaned:
        core_part, pre_part = cleaned.split("-", 1)
    else:
        core_part, pre_part = cleaned, ""
    nums = [int(n) for n in re.findall(r"\d+", core_part)]
    return (tuple(nums) if nums else (0,)), pre_part.lower()


def parse_version_tuple(version_str: str) -> tuple[int, ...]:
    nums, _ = _split_version(version_str)
    return nums


def _normalize_version_pair(a: tuple[int, ...], b: tuple[int, ...]) -> tuple[tuple[int, ...], tuple[int, ...]]:
    """Pads shorter numeric version tuples with trailing zeros (so 1.2 == 1.2.0)."""
    max_len = max(len(a), len(b))
    return a + (0,) * (max_len - len(a)), b + (0,) * (max_len - len(b))


def parse_date_obj(date_str: str) -> datetime.date | None:
    if not date_str:
        return None
    m = _DATE_RE.search(date_str)
    if not m:
        return None
    try:
        return datetime.date.fromisoformat(m.group(1))
    except ValueError:
        return None


def is_remote_newer(remote: RemoteCore, local: InstalledCore) -> bool:
    r_raw_nums, r_pre = _split_version(remote.version)
    l_raw_nums, l_pre = _split_version(local.version)
    r_ver, l_ver = _normalize_version_pair(r_raw_nums, l_raw_nums)
    if r_ver != l_ver:
        return r_ver > l_ver
    if r_pre != l_pre:
        # Final release (empty prerelease) is newer than any prerelease
        if not r_pre:
            return True
        if not l_pre:
            return False
        return r_pre > l_pre
    r_date = parse_date_obj(remote.updated_date)
    l_date = parse_date_obj(local.updated_date)
    if r_date and l_date and r_date != l_date:
        return r_date > l_date
    return False


def _validate_http_url(url: str) -> None:
    scheme = urllib.parse.urlparse(url).scheme.lower()
    if scheme not in ("http", "https"):
        raise RuntimeError(f"Unsupported URL scheme: {scheme or '<empty>'}")


def fetch_url_bytes_and_name(url: str, timeout: int = 25) -> tuple[bytes, str, str]:
    """Downloads URL content (bounded to MAX_DOWNLOAD_BYTES) and returns (bytes, final_url, safe_filename)."""
    _validate_http_url(url)
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        final_url = resp.geturl() or url
        _validate_http_url(final_url)
        disposition = resp.headers.get("Content-Disposition", "")
        fname = ""
        m = _CONTENT_DISP_RE.search(disposition)
        if m:
            fname = Path(urllib.parse.unquote(m.group(1)).strip()).name
        if not fname:
            fname = Path(urllib.parse.urlparse(final_url).path).name

        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = resp.read(65536)
            if not chunk:
                break
            total += len(chunk)
            if total > MAX_DOWNLOAD_BYTES:
                raise RuntimeError(f"Download exceeded {MAX_DOWNLOAD_BYTES // (1024 * 1024)} MiB limit")
            chunks.append(chunk)
        return b"".join(chunks), final_url, fname


def fetch_url_bytes(url: str, timeout: int = 20) -> bytes:
    data, _, _ = fetch_url_bytes_and_name(url, timeout=timeout)
    return data


def _extract_cores_from_json_blob(data: Any) -> list[RemoteCore]:
    results: list[RemoteCore] = []
    items = data if isinstance(data, list) else data.get("cores", []) if isinstance(data, dict) else []
    if not isinstance(items, list):
        return results

    for item in items:
        if not isinstance(item, dict):
            continue
        core_id = str(item.get("id") or item.get("core_id") or item.get("slug") or "").strip()
        if not is_valid_core_id(core_id):
            continue
        name = str(item.get("name") or item.get("title") or core_id).strip()
        author = str(item.get("author") or "").strip()
        version = str(item.get("version") or "0.0.0").strip()
        updated = str(item.get("date") or item.get("updated") or item.get("updated_at") or "").strip()
        desc = str(item.get("description") or "").strip()
        dl = item.get("download_url") or item.get("url") or item.get("zip_url")
        results.append(RemoteCore(
            core_id=core_id,
            name=name,
            author=author,
            version=version,
            updated_date=updated,
            description=desc or "FPGA core for Game Bub.",
            download_url=str(dl) if dl else None,
        ))
    return results


def _split_title_and_description_from_lines(lines: list[str], flat_text: str, core_id: str) -> tuple[str, str]:
    """Extracts a clean core title and description from parsed cell lines or fallback text."""
    cleaned_lines = [ln for ln in lines if ln.strip() and ln.strip() != core_id]
    if cleaned_lines:
        if core_id and cleaned_lines[-1].endswith(core_id):
            tail_trimmed = cleaned_lines[-1][: -len(core_id)].strip()
            if tail_trimmed:
                cleaned_lines[-1] = tail_trimmed
            else:
                cleaned_lines.pop()

    if len(cleaned_lines) >= 2:
        title = cleaned_lines[0].strip()
        desc = " ".join(cleaned_lines[1:]).strip()
        if title and desc.startswith(title) and len(desc) > len(title) + 3:
            desc = desc[len(title):].lstrip(" :-—–").strip()
        return title or core_id, desc or "FPGA core for Game Bub."

    text = (cleaned_lines[0] if cleaned_lines else flat_text).strip()
    if core_id:
        text = re.sub(rf"(?:\s+{re.escape(core_id)})+$", "", text).strip()

    words = text.split()
    for split_at in range(2, min(len(words), 7)):
        prefix = " ".join(words[:split_at])
        rest = " ".join(words[split_at:])
        if rest.startswith(prefix):
            desc = rest.strip()
            return prefix, desc or "FPGA core for Game Bub."

    for sep in (": ", " — ", " – "):
        if sep in text:
            head, tail = text.split(sep, 1)
            if 2 <= len(head) <= 45 and len(tail) > 10:
                return head.strip(), tail.strip()

    if len(text) <= 42:
        return text or core_id, "FPGA core for Game Bub."

    m = re.match(r"^([A-Za-z0-9()/+&._ -]{3,42}?)\s+([A-Z][a-z]+(?:\s+[a-z0-9()/+&.,'-]+){2,}.*)$", text)
    if m:
        return m.group(1).strip(), m.group(2).strip()

    return text[:42].rsplit(" ", 1)[0] or text[:42], text


def _pick_download_link(row_links: list[str]) -> str | None:
    """Chooses the best archive or download link from a table row."""
    if not row_links:
        return None
    for lnk in row_links:
        lower_path = urllib.parse.urlparse(lnk).path.lower()
        if lower_path.endswith(ARCHIVE_EXTS):
            return lnk
    for lnk in row_links:
        low = lnk.lower()
        if "download" in low or "release" in low or "/zip" in low or "archive" in low:
            return lnk
    return row_links[0]


def parse_remote_directory(text: str, base_url: str = DIRECTORY_URL) -> list[RemoteCore]:
    """Parses cores from raw JSON or HTML directory text."""
    stripped = text.lstrip()
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            parsed_json = json.loads(stripped)
            cores = _extract_cores_from_json_blob(parsed_json)
            if cores:
                return sorted(cores, key=lambda c: c.name.lower())
        except json.JSONDecodeError:
            pass

    parser = _TableAndLinkParser(base_url)
    parser.feed(text)

    cores_by_id: dict[str, RemoteCore] = {}
    for row in parser.rows:
        cells = [c["text"] for c in row]
        row_links = [lnk for c in row for lnk in c["links"]]
        joined = " | ".join(cells)

        lower_joined = joined.lower()
        if "core id" in lower_joined and "version" in lower_joined:
            continue

        id_match = None
        for m in _CORE_ID_FIND_RE.finditer(joined):
            candidate = m.group(1)
            left, right = candidate.split(".", 1)
            if left and right and not right.isdigit():
                id_match = m
                break
            if left and right and not id_match:
                id_match = m

        if not id_match:
            continue

        core_id = id_match.group(1)
        if not is_valid_core_id(core_id):
            continue

        first_cell = row[0] if row else {"text": core_id, "lines": [core_id]}
        name, description = _split_title_and_description_from_lines(
            first_cell.get("lines", []),
            first_cell.get("text", core_id),
            core_id,
        )
        author = core_id.split(".", 1)[0]
        version = ""
        updated_date = ""

        for idx, cell in enumerate(cells[1:], start=1):
            c_clean = cell.strip()
            if not c_clean or c_clean == core_id:
                continue
            if _DATE_FULL_RE.fullmatch(c_clean):
                updated_date = c_clean
            elif _VERSION_FULL_RE.fullmatch(c_clean) and not version:
                version = c_clean.lstrip("vV")
            elif idx == 1 and not re.search(r"\d", c_clean):
                author = c_clean
            elif len(c_clean) <= 24 and not re.search(r"\s{2,}", c_clean) and not version and re.search(r"\d", c_clean):
                version = c_clean.lstrip("vV")

        dl_url = _pick_download_link(row_links)

        cores_by_id[core_id] = RemoteCore(
            core_id=core_id,
            name=name,
            author=author,
            version=version or "0.0.0",
            updated_date=updated_date,
            description=description,
            download_url=dl_url,
        )

    if not cores_by_id:
        for script in parser.script_texts:
            for match in re.finditer(r"(\[[\s\S]{20,}\]|\{[\s\S]{20,}\})", script):
                try:
                    obj = json.loads(match.group(1))
                    for c in _extract_cores_from_json_blob(obj):
                        cores_by_id[c.core_id] = c
                except json.JSONDecodeError:
                    continue

    return sorted(cores_by_id.values(), key=lambda c: c.name.lower())


def fetch_remote_cores() -> list[RemoteCore]:
    """Fetches and parses cores from https://cores.gamebub.net/."""
    raw = fetch_url_bytes(DIRECTORY_URL)
    return parse_remote_directory(raw.decode("utf-8", errors="replace"), DIRECTORY_URL)


def load_local_state() -> dict[str, dict[str, str]]:
    if not STATE_FILE.exists():
        return {}
    try:
        data = json.loads(STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (json.JSONDecodeError, OSError):
        return {}


def save_local_state(state: dict[str, dict[str, str]]) -> None:
    tmp_path = STATE_FILE.with_name(STATE_FILE.name + ".tmp")
    tmp_path.write_text(json.dumps(state, indent=2), encoding="utf-8")
    os.replace(tmp_path, STATE_FILE)


def scan_installed_cores() -> dict[str, InstalledCore]:
    installed: dict[str, InstalledCore] = {}
    if not CORES_DIR.exists():
        return installed

    state = load_local_state()
    for entry in sorted(CORES_DIR.iterdir()):
        if not entry.is_dir() or entry.name.startswith(".tmp_"):
            continue

        core_id = entry.name
        name = core_id
        author = core_id.split(".", 1)[0] if "." in core_id else ""
        version = ""
        updated_date = ""

        core_json_path = entry / "core.json"
        if core_json_path.exists():
            try:
                meta_root = json.loads(core_json_path.read_text(encoding="utf-8"))
                meta = meta_root.get("metadata", meta_root) if isinstance(meta_root, dict) else {}
                if isinstance(meta, dict):
                    name = str(meta.get("name") or name)
                    author = str(meta.get("author") or author)
                    version = str(meta.get("version") or "")
            except (json.JSONDecodeError, OSError):
                pass

        if core_id in state and isinstance(state[core_id], dict):
            if not version:
                version = str(state[core_id].get("version") or "")
            updated_date = str(state[core_id].get("updated_date") or "")

        if not updated_date:
            try:
                updated_date = datetime.date.fromtimestamp(entry.stat().st_mtime).isoformat()
            except OSError:
                updated_date = ""

        installed[core_id] = InstalledCore(
            core_id=core_id,
            name=name,
            author=author,
            version=version or "unknown",
            updated_date=updated_date,
            path=entry,
        )

    return installed


def build_core_items(remote_cores: list[RemoteCore], installed: dict[str, InstalledCore]) -> list[CoreItem]:
    items: list[CoreItem] = []
    seen_ids: set[str] = set()

    for rc in remote_cores:
        seen_ids.add(rc.core_id)
        loc = installed.get(rc.core_id)
        if not loc:
            status = "Not Installed"
            needs_update = False
            inst_ver = "-"
        elif is_remote_newer(rc, loc):
            status = "Update Ready"
            needs_update = True
            inst_ver = loc.version
        else:
            status = "Up to Date"
            needs_update = False
            inst_ver = loc.version

        items.append(CoreItem(
            remote=rc,
            installed=loc,
            core_id=rc.core_id,
            name=rc.name,
            author=rc.author or (rc.core_id.split(".", 1)[0] if "." in rc.core_id else "-"),
            description=rc.description,
            installed_ver=inst_ver,
            remote_ver=rc.version,
            updated_date=rc.updated_date or (loc.updated_date if loc else "-"),
            status=status,
            needs_update=needs_update,
        ))

    for core_id, loc in sorted(installed.items()):
        if core_id not in seen_ids:
            items.append(CoreItem(
                remote=None,
                installed=loc,
                core_id=loc.core_id,
                name=loc.name,
                author=loc.author or "-",
                description="Installed locally on SD card (not listed in remote directory).",
                installed_ver=loc.version,
                remote_ver="-",
                updated_date=loc.updated_date or "-",
                status="Local Only",
                needs_update=False,
            ))

    return items


def _safe_extract_zip(zip_path: Path, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            # Reject symlinks encoded in Unix external_attr (0o120000)
            unix_mode = member.external_attr >> 16
            if (unix_mode & 0o170000) == 0o120000:
                raise RuntimeError(f"Unsafe symlink in zip archive: {member.filename}")
            target = (dest_resolved / member.filename).resolve()
            if not target.is_relative_to(dest_resolved):
                raise RuntimeError(f"Unsafe path in archive: {member.filename}")
        zf.extractall(dest_resolved)


def _safe_extract_tar(tar_path: Path, dest_dir: Path) -> None:
    dest_resolved = dest_dir.resolve()
    with tarfile.open(tar_path, "r:*") as tf:
        members = tf.getmembers()
        for member in members:
            if member.issym() or member.islnk() or member.isdev() or member.isfifo():
                raise RuntimeError(f"Unsafe special entry in tar archive: {member.name}")
            target = (dest_resolved / member.name).resolve()
            if not target.is_relative_to(dest_resolved):
                raise RuntimeError(f"Unsafe path in archive: {member.name}")
        for member in members:
            tf.extract(member, dest_resolved, set_attrs=False)


def _read_core_json_id(core_dir: Path) -> str:
    """Returns metadata.id from core.json inside core_dir, or empty string if unavailable."""
    core_json = core_dir / "core.json"
    if not core_json.is_file():
        return ""
    try:
        doc = json.loads(core_json.read_text(encoding="utf-8"))
        if isinstance(doc, dict):
            meta = doc.get("metadata", doc)
            if isinstance(meta, dict):
                val = meta.get("id")
                if isinstance(val, str):
                    return val.strip()
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        pass
    return ""


def _has_bitstream_from_core_json(core_dir: Path) -> bool:
    """Returns True if core.json references at least one existing .bit file inside core_dir."""
    core_json = core_dir / "core.json"
    if not core_json.is_file():
        return False
    try:
        doc = json.loads(core_json.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        return False
    if not isinstance(doc, dict):
        return False
    bitstreams = doc.get("bitstreams")
    if not isinstance(bitstreams, list):
        return False
    base = core_dir.resolve()
    for entry in bitstreams:
        if not isinstance(entry, dict):
            continue
        fname = entry.get("filename")
        if not isinstance(fname, str) or not fname.lower().endswith(".bit"):
            continue
        try:
            candidate = (base / fname).resolve()
        except OSError:
            continue
        if candidate.is_relative_to(base) and candidate.is_file():
            return True
    return False


def _is_valid_core_dir(directory: Path) -> bool:
    """Returns True if directory contains at least a .json file and a .bit file."""
    if not directory.is_dir():
        return False
    has_json = False
    has_bit = False
    try:
        for entry in directory.iterdir():
            if entry.name.startswith("._") or not entry.is_file():
                continue
            suffix = entry.suffix.lower()
            if suffix == ".json":
                has_json = True
            elif suffix == ".bit":
                has_bit = True
            if has_json and has_bit:
                return True
    except OSError:
        return False
    if has_json and _has_bitstream_from_core_json(directory):
        return True
    return False


def _find_valid_core_dirs(staging_dir: Path) -> list[Path]:
    """Finds all directories under staging_dir that contain at least a .bit and .json file."""
    found: list[Path] = []
    for root_str, dirnames, _filenames in os.walk(staging_dir):
        dirnames[:] = sorted(d for d in dirnames if d.lower() not in _IGNORED_ARCHIVE_DIRS)
        cur = Path(root_str)
        if _is_valid_core_dir(cur):
            found.append(cur)
    return found


def _find_archive_readme(staging_dir: Path) -> tuple[str, str] | None:
    """Finds the best README (or INSTALL) text file in staging_dir, preferring the archive root.

    Returns (relative_posix_path, text) or None if no readable README is found.
    """
    matches: list[tuple[tuple[int, int, str], Path, str]] = []
    for root_str, dirnames, filenames in os.walk(staging_dir):
        dirnames[:] = sorted(d for d in dirnames if d.lower() not in _IGNORED_ARCHIVE_DIRS)
        cur = Path(root_str)
        for fname in filenames:
            if fname.startswith("._"):
                continue
            fpath = cur / fname
            if not fpath.is_file():
                continue
            suffix = fpath.suffix.lower()
            if suffix not in _README_TEXT_EXTS:
                continue
            stem = fpath.stem.lower() if suffix else fname.lower()
            if stem == "readme":
                priority = 0
            elif stem.startswith("readme"):
                priority = 1
            elif stem == "install":
                priority = 2
            else:
                continue
            rel_parts = fpath.relative_to(staging_dir).parts
            rel_posix = "/".join(rel_parts)
            matches.append(((len(rel_parts), priority, rel_posix.lower()), fpath, rel_posix))

    if not matches:
        return None

    matches.sort(key=lambda item: item[0])
    for _, fpath, rel_posix in matches:
        try:
            with fpath.open("rb") as fh:
                raw = fh.read(_MAX_README_BYTES + 1)
            truncated = len(raw) > _MAX_README_BYTES
            if truncated:
                raw = raw[:_MAX_README_BYTES]
            text = raw.decode("utf-8", errors="replace").strip()
            if not text:
                continue
            if truncated:
                text += "\n\n... (README truncated)"
            return rel_posix, text
        except OSError:
            continue
    return None


def _format_core_dir_summary(core_dir: Path) -> str:
    """Returns a concise summary of files inside a core folder for display in selection UI."""
    try:
        files = sorted(
            p.name for p in core_dir.iterdir()
            if p.is_file() and not p.name.startswith("._") and p.name != ".DS_Store"
        )
    except OSError:
        return ""
    if not files:
        return ""
    if len(files) <= 5:
        return ", ".join(files)
    return f"{', '.join(files[:4])}, ... ({len(files)} files)"


def _resolve_extracted_core_candidates(staging_dir: Path, core_id: str) -> list[Path]:
    """Returns ranked valid core folder candidates for core_id inside an extracted archive.

    Prioritizes valid core folders inside a 'cores' (or 'core') directory (shallowest first)
    so unrelated source code, documentation, licenses, firmware images, or sibling cores are
    discarded. When multiple matching profiles exist for the same core (e.g. stock firmware
    vs. custom firmware variants), returns all matching candidates in preference order so the
    caller can let the user choose. Raises RuntimeError if no valid core folder is found or
    if multiple unrelated cores exist with none matching core_id.
    """
    candidates = _find_valid_core_dirs(staging_dir)
    if not candidates:
        raise RuntimeError(
            f"No valid core folder (containing at least a .bit and .json file) found in archive for '{core_id}'"
        )

    lower_id = core_id.lower()
    short_name_lower = core_id.split(".", 1)[-1].lower() if "." in core_id else lower_id

    def _score(d: Path) -> tuple[bool, bool, tuple[int, ...], tuple[str, ...]]:
        rel_parts = d.relative_to(staging_dir).parts
        lower_parts = tuple(p.lower() for p in rel_parts)
        if "cores" in lower_parts:
            cores_priority = 0
            cores_idx = lower_parts.index("cores")
        elif "core" in lower_parts:
            cores_priority = 1
            cores_idx = lower_parts.index("core")
        else:
            cores_priority = 2
            cores_idx = 999
        meta_id = _read_core_json_id(d)
        has_core_json = (d / "core.json").is_file()

        if meta_id == core_id:
            meta_match = 0
        elif meta_id and meta_id.lower() == lower_id:
            meta_match = 1
        elif not meta_id:
            meta_match = 2
        else:
            meta_match = 3

        if d.name == core_id:
            name_match = 0
        elif d.name.lower() == lower_id:
            name_match = 1
        elif d.name.lower() == short_name_lower:
            name_match = 2
        else:
            name_match = 3

        dir_looks_like_other_core_id = (
            name_match > 1 and "." in d.name and is_valid_core_id(d.name)
        )
        explicit_mismatch = (meta_match == 3 and name_match > 1) or (
            meta_match == 2 and dir_looks_like_other_core_id
        )
        id_matched = meta_match <= 1 or name_match <= 1
        rank = (
            1 if explicit_mismatch else 0,
            cores_priority,
            cores_idx,
            meta_match,
            name_match,
            0 if has_core_json else 1,
            len(rel_parts),
        )
        return explicit_mismatch, id_matched, rank, rel_parts

    scored = [(d, *_score(d)) for d in candidates]
    matching = [item for item in scored if not item[1]]

    if not matching:
        if len(scored) > 1:
            distinct_ids = {(_read_core_json_id(d) or d.name).lower() for d, _, _, _, _ in scored}
            if len(distinct_ids) > 1:
                raise RuntimeError(
                    f"Archive contains multiple cores ({', '.join(sorted(distinct_ids))}), "
                    f"none matching '{core_id}'"
                )
        scored.sort(key=lambda item: (item[3], item[4]))
        return [item[0] for item in scored]

    id_matched_items = [item for item in matching if item[2]]
    eligible = id_matched_items if id_matched_items else matching
    eligible.sort(key=lambda item: (item[3], item[4]))
    return [item[0] for item in eligible]


def _resolve_extracted_core_root(staging_dir: Path, core_id: str) -> Path:
    """Finds the top-ranked valid core folder inside an extracted archive."""
    return _resolve_extracted_core_candidates(staging_dir, core_id)[0]


def _prompt_core_variant_cli(
    remote: RemoteCore,
    candidates: list[Path],
    staging_dir: Path,
    readme: tuple[str, str] | None,
) -> Path | None:
    """Interactive terminal prompt when an archive contains multiple valid core profiles."""
    print(f"\nMultiple valid core profiles found for {remote.name} ({remote.core_id}):")
    if readme:
        readme_name, readme_text = readme
        print(f"--- {readme_name} ---")
        print(readme_text)
        print("-" * (len(readme_name) + 8))
    else:
        print("(No README found in archive.)")

    for idx, cand in enumerate(candidates, start=1):
        rel = cand.relative_to(staging_dir).as_posix()
        suffix = " (default)" if idx == 1 else ""
        summary = _format_core_dir_summary(cand)
        extra = f" [{summary}]" if summary else ""
        print(f"  [{idx}] {rel}{suffix}{extra}")

    while True:
        try:
            choice = input(f"Select profile [1-{len(candidates)}, Enter=1, s=skip]: ").strip().lower()
        except (EOFError, KeyboardInterrupt):
            print()
            return None
        if choice == "":
            return candidates[0]
        if choice in ("s", "skip", "q", "cancel"):
            return None
        if choice.isdigit():
            num = int(choice)
            if 1 <= num <= len(candidates):
                return candidates[num - 1]
        print(f"Please enter a number between 1 and {len(candidates)}, Enter for default, or 's' to skip.")


def _prompt_core_variant_tk(
    parent: Any,
    remote: RemoteCore,
    candidates: list[Path],
    staging_dir: Path,
    readme: tuple[str, str] | None,
) -> Path | None:
    """Thread-safe Tkinter dialog prompting the user to pick among multiple core profiles."""
    import tkinter as tk
    import tkinter.font as tkfont
    from tkinter import scrolledtext, ttk

    done_event = threading.Event()
    selection: list[Path | None] = [None]

    def _open_dialog() -> None:
        try:
            if not parent.winfo_exists():
                done_event.set()
                return

            bg_main = "#f4f6f9"
            card_bg = "#ffffff"
            card_selected = "#e8f1ff"
            card_border = "#d9e0ea"
            accent_blue = "#1d63ed"
            text_dark = "#18202c"
            text_muted = "#5a6577"

            families = set(tkfont.families())
            title_font = "Segoe UI" if "Segoe UI" in families else "TkDefaultFont"
            mono_font = (
                "Consolas" if "Consolas" in families
                else "Menlo" if "Menlo" in families
                else "DejaVu Sans Mono" if "DejaVu Sans Mono" in families
                else "TkFixedFont"
            )

            dlg = tk.Toplevel(parent)
            dlg.title(f"Select Core Profile — {remote.name}")
            dlg.geometry("740x560")
            dlg.minsize(540, 400)
            dlg.configure(bg=bg_main)
            dlg.transient(parent)
            dlg.grab_set()

            header = tk.Frame(dlg, bg=bg_main, padx=16, pady=12)
            header.pack(fill="x")
            tk.Label(
                header,
                text=f"Multiple core profiles found for {remote.name} ({remote.core_id})",
                font=(title_font, 12, "bold"),
                bg=bg_main,
                fg=text_dark,
                anchor="w",
                justify="left",
            ).pack(fill="x")
            tk.Label(
                header,
                text=f"Choose which folder to install into ./cores/{remote.core_id}/:",
                font=("TkDefaultFont", 9),
                bg=bg_main,
                fg=text_muted,
                anchor="w",
            ).pack(fill="x", pady=(2, 0))

            options_frame = tk.Frame(dlg, bg=bg_main, padx=16)
            options_frame.pack(fill="x", pady=(0, 10))

            selected_idx = tk.IntVar(value=0)
            option_rows: list[tuple[tk.Frame, list[tk.Widget]]] = []

            def _refresh_option_styles(*_args: Any) -> None:
                cur = selected_idx.get()
                for i, (row_frame, row_widgets) in enumerate(option_rows):
                    is_sel = i == cur
                    bg = card_selected if is_sel else card_bg
                    row_frame.configure(
                        bg=bg,
                        highlightbackground=accent_blue if is_sel else card_border,
                        highlightthickness=2 if is_sel else 1,
                    )
                    for w in row_widgets:
                        if isinstance(w, tk.Radiobutton):
                            w.configure(bg=bg, activebackground=bg)
                        else:
                            w.configure(bg=bg)

            for idx, cand in enumerate(candidates):
                rel = cand.relative_to(staging_dir).as_posix()
                label_text = f"{rel}  (Default)" if idx == 0 else rel
                summary = _format_core_dir_summary(cand)

                row = tk.Frame(
                    options_frame,
                    bg=card_bg,
                    highlightbackground=card_border,
                    highlightthickness=1,
                    padx=10,
                    pady=6,
                )
                row.pack(fill="x", pady=(0, 6))

                rb = tk.Radiobutton(
                    row,
                    text=label_text,
                    variable=selected_idx,
                    value=idx,
                    bg=card_bg,
                    activebackground=card_bg,
                    fg=text_dark,
                    font=("TkDefaultFont", 10, "bold"),
                    anchor="w",
                )
                rb.pack(fill="x", anchor="w")

                widgets: list[tk.Widget] = [rb]
                if summary:
                    sub = tk.Label(
                        row,
                        text=summary,
                        bg=card_bg,
                        fg=text_muted,
                        font=("TkDefaultFont", 8),
                        anchor="w",
                    )
                    sub.pack(fill="x", padx=(22, 0))
                    widgets.append(sub)
                    sub.bind("<Button-1>", lambda _e, i=idx: selected_idx.set(i))

                row.bind("<Button-1>", lambda _e, i=idx: selected_idx.set(i))
                option_rows.append((row, widgets))

            selected_idx.trace_add("write", _refresh_option_styles)
            _refresh_option_styles()

            readme_frame = tk.Frame(dlg, bg=bg_main, padx=16)
            readme_frame.pack(fill="both", expand=True)

            if readme:
                readme_path, readme_text = readme
                readme_heading = f"Archive Guidance ({readme_path}):"
            else:
                readme_heading = "Archive Guidance (No README file found in archive):"
                readme_text = "No README file was found in this archive. Select the profile folder above to install."

            tk.Label(
                readme_frame,
                text=readme_heading,
                font=("TkDefaultFont", 9, "bold"),
                bg=bg_main,
                fg=text_dark,
                anchor="w",
            ).pack(fill="x", pady=(0, 4))

            readme_box = scrolledtext.ScrolledText(
                readme_frame,
                wrap="word",
                font=(mono_font, 9),
                bg=card_bg,
                fg=text_dark,
                padx=8,
                pady=6,
            )
            readme_box.insert("1.0", readme_text)
            readme_box.configure(state="disabled")
            readme_box.pack(fill="both", expand=True)

            btn_bar = tk.Frame(dlg, bg=bg_main, padx=16, pady=12)
            btn_bar.pack(fill="x")

            def _confirm(_event: Any = None) -> None:
                idx = selected_idx.get()
                if 0 <= idx < len(candidates):
                    selection[0] = candidates[idx]
                dlg.destroy()

            def _cancel(_event: Any = None) -> None:
                selection[0] = None
                dlg.destroy()

            ttk.Button(btn_bar, text="Install Selected Profile", command=_confirm).pack(side="right", padx=(8, 0))
            ttk.Button(btn_bar, text="Skip / Cancel", command=_cancel).pack(side="right")

            dlg.protocol("WM_DELETE_WINDOW", _cancel)
            dlg.bind("<Return>", _confirm)
            dlg.bind("<Escape>", _cancel)
            dlg.lift()
            try:
                dlg.focus_force()
            except tk.TclError:
                dlg.focus_set()
            dlg.wait_window()
        except tk.TclError:
            selection[0] = None
        finally:
            done_event.set()

    if threading.current_thread() is threading.main_thread():
        _open_dialog()
    else:
        parent.after(0, _open_dialog)
        done_event.wait()
    return selection[0]


def _replace_dir_atomically(source_root: Path, target_dir: Path) -> None:
    """Replaces target_dir with source_root safely, restoring the previous directory on error."""
    backup_dir = target_dir.parent / f".tmp_backup_{target_dir.name}"
    if backup_dir.exists():
        shutil.rmtree(backup_dir)

    had_existing = target_dir.exists()
    if had_existing:
        shutil.move(str(target_dir), str(backup_dir))

    try:
        shutil.copytree(
            source_root,
            target_dir,
            ignore=shutil.ignore_patterns("__MACOSX", ".DS_Store", "._*"),
        )
    except Exception:
        if target_dir.exists():
            shutil.rmtree(target_dir, ignore_errors=True)
        if had_existing and backup_dir.exists():
            shutil.move(str(backup_dir), str(target_dir))
        raise
    else:
        if backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)


def _extract_download_url_from_html(html_bytes: bytes, base_url: str) -> str | None:
    """If a link pointed to a webpage instead of a direct archive, look for an archive link on that page."""
    text = html_bytes.decode("utf-8", errors="replace")
    parser = _TableAndLinkParser(base_url)
    parser.feed(text)
    candidates: list[str] = []
    for lnk in parser.all_links:
        if urllib.parse.urlparse(lnk).path.lower().endswith(ARCHIVE_EXTS):
            candidates.append(lnk)
    for m in _HTML_ARCHIVE_HREF_RE.finditer(text):
        candidates.append(urllib.parse.urljoin(base_url, m.group(1)))
    if not candidates:
        return None
    for lnk in candidates:
        if "/releases/download/" in urllib.parse.urlparse(lnk).path.lower():
            return lnk
    for lnk in candidates:
        if "/archive/" not in urllib.parse.urlparse(lnk).path.lower():
            return lnk
    return candidates[0]


def install_or_update_core(
    remote: RemoteCore,
    existing: InstalledCore | None,
    log_fn: Callable[[str], None] = print,
    choose_core_fn: Callable[[RemoteCore, list[Path], Path, tuple[str, str] | None], Path | None] | None = None,
) -> bool:
    """Downloads the archive, extracts only the validated core folder, and installs it into ./cores/<core_id>/."""
    if not is_valid_core_id(remote.core_id):
        log_fn(f"[ERR] Invalid core ID '{remote.core_id}'; refusing to install.")
        return False

    CORES_DIR.mkdir(parents=True, exist_ok=True)
    target_dir = CORES_DIR / remote.core_id

    if not remote.download_url:
        log_fn(
            f"[!] No direct archive link for '{remote.core_id}'. "
            f"Download '{remote.name}' ({remote.version}) from {DIRECTORY_URL} into {target_dir}"
        )
        return False

    tmp_archive = SCRIPT_DIR / f".tmp_{remote.core_id}.archive"
    staging_dir = SCRIPT_DIR / f".tmp_extract_{remote.core_id}"
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    staging_dir.mkdir(parents=True, exist_ok=True)

    try:
        log_fn(f"Downloading {remote.name} (v{remote.version})...")
        archive_bytes, final_url, suggested_name = fetch_url_bytes_and_name(remote.download_url)

        if not zipfile.is_zipfile(io.BytesIO(archive_bytes)) and not archive_bytes.startswith(b"\x1f\x8b"):
            head_snippet = archive_bytes[:512].lstrip().lower()
            if head_snippet.startswith((b"<!doctype html", b"<html")):
                nested_dl = _extract_download_url_from_html(archive_bytes, final_url)
                if nested_dl:
                    log_fn(f"Following release link to {nested_dl}...")
                    archive_bytes, final_url, suggested_name = fetch_url_bytes_and_name(nested_dl)

        tmp_archive.write_bytes(archive_bytes)
        lower_name = (suggested_name or urllib.parse.urlparse(final_url).path).lower()

        is_zip = zipfile.is_zipfile(tmp_archive) or lower_name.endswith(".zip")
        is_tar = not is_zip and (
            archive_bytes.startswith(b"\x1f\x8b")
            or lower_name.endswith((".tar.gz", ".tgz", ".tar", ".tar.bz2", ".tar.xz"))
            or tarfile.is_tarfile(str(tmp_archive))
        )

        if not (is_zip or is_tar):
            raw_name = suggested_name or Path(urllib.parse.urlparse(final_url).path).name or "download"
            safe_name = Path(raw_name).name or "download"
            raise RuntimeError(
                f"Downloaded file '{safe_name}' is not a supported archive (.zip/.tar) containing a core"
            )

        if is_zip:
            _safe_extract_zip(tmp_archive, staging_dir)
        else:
            _safe_extract_tar(tmp_archive, staging_dir)

        candidates = _resolve_extracted_core_candidates(staging_dir, remote.core_id)
        if len(candidates) > 1:
            rel_paths = [c.relative_to(staging_dir).as_posix() for c in candidates]
            if choose_core_fn is not None:
                readme = _find_archive_readme(staging_dir)
                chosen = choose_core_fn(remote, candidates, staging_dir, readme)
                if chosen is None:
                    log_fn(f"[!] Skipped {remote.core_id}: profile selection cancelled.")
                    return False
                if chosen not in candidates:
                    raise RuntimeError(f"Selected profile '{chosen}' is not a valid candidate for '{remote.core_id}'")
                source_root = chosen
            else:
                log_fn(f"[i] Multiple core profiles found ({', '.join(rel_paths)}); using default '{rel_paths[0]}'.")
                source_root = candidates[0]
        else:
            source_root = candidates[0]

        rel_source = source_root.relative_to(staging_dir).as_posix()
        if rel_source != ".":
            log_fn(f"Selected core folder '{rel_source}' from archive.")
        _replace_dir_atomically(source_root, target_dir)

        state = load_local_state()
        state[remote.core_id] = {
            "version": remote.version,
            "updated_date": remote.updated_date or datetime.date.today().isoformat(),
        }
        save_local_state(state)
        log_fn(f"[OK] Installed {remote.core_id} -> {target_dir}")
        return True

    except (urllib.error.URLError, TimeoutError, OSError, RuntimeError, zipfile.BadZipFile, tarfile.TarError) as exc:
        log_fn(f"[ERR] Failed {remote.core_id}: {exc}")
        return False
    finally:
        tmp_archive.unlink(missing_ok=True)
        if staging_dir.exists():
            shutil.rmtree(staging_dir, ignore_errors=True)


def remove_core_direct(
    core_id: str,
    installed: dict[str, InstalledCore],
    log_fn: Callable[[str], None] = print,
) -> bool:
    core = installed.get(core_id)
    if not core or not core.path.exists():
        log_fn(f"[!] Core '{core_id}' is not installed.")
        return False

    try:
        shutil.rmtree(core.path)
        state = load_local_state()
        state.pop(core_id, None)
        save_local_state(state)
        log_fn(f"[OK] Removed {core_id}.")
        return True
    except OSError as exc:
        log_fn(f"[ERR] Could not remove {core_id}: {exc}")
        return False


def launch_gui() -> None:
    """Point-and-click desktop UI for browsing, marking, installing, updating, and removing cores."""
    import tkinter as tk
    import tkinter.font as tkfont
    from tkinter import messagebox, scrolledtext, ttk

    root = tk.Tk()
    root.title(f"Game Bub Core Updater v{__version__}")
    root.geometry("920x680")
    root.minsize(720, 480)

    style = ttk.Style(root)
    try:
        style.theme_use("clam")
    except tk.TclError:
        pass

    bg_main = "#f4f6f9"
    card_bg = "#ffffff"
    card_selected = "#e8f1ff"
    card_border = "#d9e0ea"
    text_dark = "#18202c"
    text_muted = "#5a6577"
    accent_blue = "#1d63ed"
    accent_green = "#15803d"
    accent_amber = "#b45309"

    root.configure(bg=bg_main)

    all_items: list[CoreItem] = []
    selected_ids: set[str] = set()
    check_vars: dict[str, tk.BooleanVar] = {}
    card_registry: dict[str, tuple[tk.Frame, list[tk.Widget]]] = {}
    last_canvas_width = 0
    busy = False
    search_debounce_id: str | None = None
    resize_debounce_id: str | None = None

    title_font_family = "Segoe UI" if "Segoe UI" in tkfont.families() else "TkDefaultFont"

    top_bar = tk.Frame(root, bg=bg_main, padx=16, pady=12)
    top_bar.pack(fill="x")

    tk.Label(
        top_bar,
        text=f"Game Bub Core Updater v{__version__}",
        font=(title_font_family, 16, "bold"),
        bg=bg_main,
        fg=text_dark,
    ).pack(anchor="w")

    tk.Label(
        top_bar,
        text=f"SD Card Cores Folder: {CORES_DIR}",
        font=("TkDefaultFont", 9),
        bg=bg_main,
        fg=text_muted,
    ).pack(anchor="w", pady=(2, 8))

    filter_row = tk.Frame(top_bar, bg=bg_main)
    filter_row.pack(fill="x")

    tk.Label(filter_row, text="Search:", bg=bg_main, fg=text_dark, font=("TkDefaultFont", 10)).pack(side="left")
    search_var = tk.StringVar()
    search_entry = ttk.Entry(filter_row, textvariable=search_var, width=26)
    search_entry.pack(side="left", padx=(6, 12))

    status_filter_var = tk.StringVar(value="All")
    for label in ("All", "Update Ready", "Not Installed", "Up to Date", "Local Only"):
        ttk.Radiobutton(
            filter_row,
            text=label,
            value=label,
            variable=status_filter_var,
            command=lambda: render_cards(),
        ).pack(side="left", padx=4)

    count_label = tk.Label(filter_row, text="", bg=bg_main, fg=text_muted, font=("TkDefaultFont", 9))
    count_label.pack(side="right")

    list_frame = tk.Frame(root, bg=bg_main, padx=16)
    list_frame.pack(fill="both", expand=True)

    canvas = tk.Canvas(list_frame, bg=bg_main, highlightthickness=0)
    scrollbar = ttk.Scrollbar(list_frame, orient="vertical", command=canvas.yview)
    cards_container = tk.Frame(canvas, bg=bg_main)

    cards_window = canvas.create_window((0, 0), window=cards_container, anchor="nw")
    canvas.configure(yscrollcommand=scrollbar.set)

    canvas.pack(side="left", fill="both", expand=True)
    scrollbar.pack(side="right", fill="y")

    bottom_area = tk.Frame(root, bg=bg_main, padx=16, pady=10)
    bottom_area.pack(fill="x", side="bottom")

    btn_row = tk.Frame(bottom_area, bg=bg_main)
    btn_row.pack(fill="x", pady=(0, 8))

    install_btn = ttk.Button(btn_row, text="Install / Update Selected")
    install_btn.pack(side="left", padx=(0, 8))

    mark_upd_btn = ttk.Button(btn_row, text="Select All Updates")
    mark_upd_btn.pack(side="left", padx=(0, 8))

    clear_btn = ttk.Button(btn_row, text="Clear Selection")
    clear_btn.pack(side="left", padx=(0, 8))

    remove_btn = ttk.Button(btn_row, text="Remove Selected")
    remove_btn.pack(side="left", padx=(0, 8))

    refresh_btn = ttk.Button(btn_row, text="Refresh Directory")
    refresh_btn.pack(side="right")

    log_box = scrolledtext.ScrolledText(bottom_area, height=5, font=("TkDefaultFont", 9), state="disabled")
    log_box.pack(fill="x")

    def _on_container_configure(_event=None) -> None:
        canvas.configure(scrollregion=canvas.bbox("all"))

    def _on_canvas_configure(event) -> None:
        nonlocal last_canvas_width, resize_debounce_id
        canvas.itemconfig(cards_window, width=event.width)
        if abs(event.width - last_canvas_width) >= 8:
            last_canvas_width = event.width
            if resize_debounce_id is not None:
                root.after_cancel(resize_debounce_id)
            resize_debounce_id = root.after(100, lambda w=event.width: render_cards(width_hint=w))

    cards_container.bind("<Configure>", _on_container_configure)
    canvas.bind("<Configure>", _on_canvas_configure)

    def _widget_inside(widget: tk.Widget | None, ancestor: tk.Widget) -> bool:
        while widget is not None:
            if widget == ancestor:
                return True
            widget = getattr(widget, "master", None)
        return False

    def _on_mousewheel(event) -> None:
        # Let Text widgets (log_box, README dialogs) and modal dialogs handle their own scrolling
        widget = getattr(event, "widget", None)
        if widget is not None:
            if _widget_inside(widget, log_box) or isinstance(widget, tk.Text):
                return
            try:
                if widget.winfo_toplevel() is not root:
                    return
            except tk.TclError:
                return
        if getattr(event, "num", None) == 4:
            canvas.yview_scroll(-3, "units")
        elif getattr(event, "num", None) == 5:
            canvas.yview_scroll(3, "units")
        elif event.delta:
            # Windows sends multiples of 120; macOS sends small signed integers (±1..±5)
            if abs(event.delta) >= 120:
                step = int(-1 * (event.delta / 120))
            else:
                step = -1 if event.delta > 0 else 1
            if step:
                canvas.yview_scroll(step, "units")

    root.bind_all("<MouseWheel>", _on_mousewheel)
    root.bind_all("<Button-4>", _on_mousewheel)
    root.bind_all("<Button-5>", _on_mousewheel)

    def _update_count_label(visible_count: int | None = None) -> None:
        vis = visible_count if visible_count is not None else len(filtered_items())
        count_label.config(text=f"Showing {vis} cores  |  {len(selected_ids)} selected")

    def _apply_card_style(core_id: str) -> None:
        entry = card_registry.get(core_id)
        if not entry:
            return
        card, widgets = entry
        is_sel = core_id in selected_ids
        bg = card_selected if is_sel else card_bg
        card.configure(
            bg=bg,
            highlightbackground=accent_blue if is_sel else card_border,
            highlightthickness=2 if is_sel else 1,
        )
        for w in widgets:
            if isinstance(w, tk.Checkbutton):
                w.configure(bg=bg, activebackground=bg)
            else:
                w.configure(bg=bg)

    def set_core_selected(core_id: str, selected: bool) -> None:
        if selected:
            selected_ids.add(core_id)
        else:
            selected_ids.discard(core_id)
        var = check_vars.get(core_id)
        if var is not None:
            var.set(selected)
        _apply_card_style(core_id)
        _update_count_label()

    def toggle_core(core_id: str) -> None:
        set_core_selected(core_id, core_id not in selected_ids)

    def filtered_items() -> list[CoreItem]:
        q = search_var.get().strip().lower()
        sf = status_filter_var.get()
        result: list[CoreItem] = []
        for it in all_items:
            if sf != "All" and it.status != sf:
                continue
            if q and not (
                q in it.name.lower()
                or q in it.core_id.lower()
                or q in it.description.lower()
                or q in it.author.lower()
            ):
                continue
            result.append(it)
        return result

    def render_cards(width_hint: int | None = None) -> None:
        card_registry.clear()
        for child in cards_container.winfo_children():
            child.destroy()

        visible = filtered_items()
        _update_count_label(len(visible))

        if not visible:
            empty_lbl = tk.Label(
                cards_container,
                text="No cores match your filter.",
                bg=bg_main,
                fg=text_muted,
                font=("TkDefaultFont", 11),
                pady=24,
            )
            empty_lbl.pack(fill="x")
            return

        effective_w = width_hint if width_hint is not None else (last_canvas_width or canvas.winfo_width() or 820)
        wrap_w = max(360, effective_w - 230)

        for item in visible:
            is_sel = item.core_id in selected_ids
            bg = card_selected if is_sel else card_bg

            card = tk.Frame(
                cards_container,
                bg=bg,
                highlightbackground=accent_blue if is_sel else card_border,
                highlightthickness=2 if is_sel else 1,
                padx=12,
                pady=10,
            )
            card.pack(fill="x", pady=(0, 8))

            var = check_vars.get(item.core_id)
            if var is None:
                var = tk.BooleanVar(value=is_sel)
                check_vars[item.core_id] = var
            else:
                var.set(is_sel)

            left_col = tk.Frame(card, bg=bg)
            left_col.pack(side="left", fill="both", expand=True)

            top_line = tk.Frame(left_col, bg=bg)
            top_line.pack(fill="x")

            cb = tk.Checkbutton(
                top_line,
                variable=var,
                bg=bg,
                activebackground=bg,
                command=lambda cid=item.core_id, v=var: set_core_selected(cid, v.get()),
            )
            cb.pack(side="left", padx=(0, 6))

            title_lbl = tk.Label(
                top_line,
                text=item.name,
                bg=bg,
                fg=text_dark,
                font=("TkDefaultFont", 12, "bold"),
            )
            title_lbl.pack(side="left")

            id_lbl = tk.Label(
                top_line,
                text=f"  ({item.core_id})",
                bg=bg,
                fg=text_muted,
                font=("TkDefaultFont", 9),
            )
            id_lbl.pack(side="left", pady=(2, 0))

            desc_lbl = tk.Label(
                left_col,
                text=item.description,
                bg=bg,
                fg=text_muted,
                font=("TkDefaultFont", 9),
                justify="left",
                wraplength=wrap_w,
                anchor="w",
            )
            desc_lbl.pack(fill="x", padx=(28, 0), pady=(4, 0))

            right_col = tk.Frame(card, bg=bg, padx=8)
            right_col.pack(side="right", anchor="ne")

            status_color = text_muted
            if item.status == "Update Ready":
                status_color = accent_amber
            elif item.status == "Up to Date":
                status_color = accent_green
            elif item.status == "Local Only":
                status_color = accent_blue

            status_lbl = tk.Label(
                right_col,
                text=item.status,
                bg=bg,
                fg=status_color,
                font=("TkDefaultFont", 9, "bold"),
                anchor="e",
            )
            status_lbl.pack(anchor="e")

            ver_lbl = tk.Label(
                right_col,
                text=f"Inst: {item.installed_ver}  •  Latest: {item.remote_ver}",
                bg=bg,
                fg=text_dark,
                font=("TkDefaultFont", 9),
                anchor="e",
            )
            ver_lbl.pack(anchor="e", pady=(2, 0))

            date_lbl = tk.Label(
                right_col,
                text=f"Updated: {item.updated_date or '-'}",
                bg=bg,
                fg=text_muted,
                font=("TkDefaultFont", 8),
                anchor="e",
            )
            date_lbl.pack(anchor="e")

            styled_widgets: list[tk.Widget] = [
                left_col, top_line, cb, title_lbl, id_lbl, desc_lbl,
                right_col, status_lbl, ver_lbl, date_lbl,
            ]
            card_registry[item.core_id] = (card, styled_widgets)

            clickable_widgets = [card, left_col, top_line, title_lbl, id_lbl, desc_lbl,
                                 right_col, status_lbl, ver_lbl, date_lbl]
            for w in clickable_widgets:
                w.bind("<Button-1>", lambda _e, cid=item.core_id: toggle_core(cid))

    def _on_search_change(*_args) -> None:
        nonlocal search_debounce_id
        if search_debounce_id is not None:
            root.after_cancel(search_debounce_id)
        search_debounce_id = root.after(120, render_cards)

    search_var.trace_add("write", _on_search_change)

    def append_log(msg: str) -> None:
        def _write() -> None:
            log_box.configure(state="normal")
            log_box.insert("end", msg + "\n")
            log_box.see("end")
            log_box.configure(state="disabled")
        root.after(0, _write)

    def set_busy(is_busy: bool) -> None:
        nonlocal busy
        busy = is_busy
        state = "disabled" if is_busy else "normal"
        for b in (install_btn, mark_upd_btn, clear_btn, remove_btn, refresh_btn):
            b.configure(state=state)

    def reload_data() -> None:
        if busy:
            return
        set_busy(True)
        append_log(f"Fetching core list from {DIRECTORY_URL}...")

        def _worker() -> None:
            try:
                remotes = fetch_remote_cores()
                installed = scan_installed_cores()
                items = build_core_items(remotes, installed)

                def _apply() -> None:
                    nonlocal all_items
                    all_items = items
                    valid_ids = {i.core_id for i in all_items}
                    selected_ids.intersection_update(valid_ids)
                    append_log(f"Loaded {len(all_items)} cores.")
                    render_cards()
                    set_busy(False)

                root.after(0, _apply)
            except Exception as exc:
                append_log(f"[ERR] Could not load directory: {exc}")
                root.after(0, lambda: set_busy(False))

        threading.Thread(target=_worker, daemon=True).start()

    def on_select_updates() -> None:
        if busy:
            return
        updates = [i.core_id for i in filtered_items() if i.needs_update]
        if not updates:
            updates = [i.core_id for i in all_items if i.needs_update]
        for cid in updates:
            set_core_selected(cid, True)
        append_log(f"Selected {len(updates)} core(s) with updates.")

    def on_clear_selection() -> None:
        if busy:
            return
        for cid in list(selected_ids):
            set_core_selected(cid, False)

    def on_install_selected() -> None:
        if busy:
            return
        chosen = [i for i in all_items if i.core_id in selected_ids]
        if not chosen:
            messagebox.showinfo("No Cores Selected", "Click one or more core cards to select them first.")
            return

        set_busy(True)
        previous_remotes = [i.remote for i in all_items if i.remote]

        def _worker() -> None:
            installed_now = scan_installed_cores()
            succeeded_ids: list[str] = []
            failed_ids: list[str] = []
            def _choose_profile(
                remote: RemoteCore,
                candidates: list[Path],
                staging_dir: Path,
                readme: tuple[str, str] | None,
            ) -> Path | None:
                return _prompt_core_variant_tk(root, remote, candidates, staging_dir, readme)

            for item in chosen:
                if not item.remote:
                    append_log(f"[!] '{item.core_id}' is local-only and not listed on cores.gamebub.net.")
                    failed_ids.append(item.core_id)
                    continue
                if install_or_update_core(
                    item.remote,
                    installed_now.get(item.core_id),
                    log_fn=append_log,
                    choose_core_fn=_choose_profile,
                ):
                    succeeded_ids.append(item.core_id)
                else:
                    failed_ids.append(item.core_id)

            try:
                remotes = fetch_remote_cores()
            except Exception:
                remotes = previous_remotes

            installed_after = scan_installed_cores()
            updated_items = build_core_items(remotes, installed_after)

            def _done() -> None:
                nonlocal all_items
                all_items = updated_items
                for cid in succeeded_ids:
                    selected_ids.discard(cid)
                render_cards()
                set_busy(False)
                if failed_ids:
                    messagebox.showwarning(
                        "Completed with Notices",
                        f"Installed/updated {len(succeeded_ids)} core(s); {len(failed_ids)} skipped or failed. See log for details.",
                    )
                else:
                    messagebox.showinfo(
                        "Done",
                        f"Successfully installed/updated {len(succeeded_ids)} core(s).",
                    )

            root.after(0, _done)

        threading.Thread(target=_worker, daemon=True).start()

    def on_remove_selected() -> None:
        if busy:
            return
        installed_now = scan_installed_cores()
        removable = [i for i in all_items if i.core_id in selected_ids and i.core_id in installed_now]
        if not removable:
            messagebox.showinfo("Nothing to Remove", "Select at least one installed core to remove.")
            return

        names = "\n".join(f"• {i.name} ({i.core_id})" for i in removable)
        ok = messagebox.askyesno(
            "Confirm Removal",
            f"Delete the following core folder(s) from {CORES_DIR}?\n\n{names}",
        )
        if not ok:
            return

        set_busy(True)
        existing_remotes = [i.remote for i in all_items if i.remote]

        def _worker() -> None:
            removed_ids: list[str] = []
            for item in removable:
                if remove_core_direct(item.core_id, installed_now, log_fn=append_log):
                    removed_ids.append(item.core_id)
            updated_installed = scan_installed_cores()
            updated_items = build_core_items(existing_remotes, updated_installed)

            def _done() -> None:
                nonlocal all_items
                all_items = updated_items
                for cid in removed_ids:
                    selected_ids.discard(cid)
                render_cards()
                set_busy(False)

            root.after(0, _done)

        threading.Thread(target=_worker, daemon=True).start()

    install_btn.configure(command=on_install_selected)
    mark_upd_btn.configure(command=on_select_updates)
    clear_btn.configure(command=on_clear_selection)
    remove_btn.configure(command=on_remove_selected)
    refresh_btn.configure(command=reload_data)

    root.after(100, reload_data)
    root.mainloop()


def main() -> int:
    parser = argparse.ArgumentParser(description="Manage FPGA cores for Game Bub from cores.gamebub.net")
    parser.add_argument("--version", action="version", version=f"GemOSUpdater {__version__}")
    parser.add_argument("--update-all", action="store_true", help="Update all installed cores with newer versions")
    args = parser.parse_args()

    if args.update_all:
        print(f"Fetching core directory from {DIRECTORY_URL}...")
        try:
            remotes = fetch_remote_cores()
        except Exception as exc:
            print(f"[ERR] Could not fetch core directory: {exc}")
            return 1
        installed = scan_installed_cores()
        items = build_core_items(remotes, installed)
        updates = [i for i in items if i.needs_update and i.remote]
        if not updates:
            print("All installed cores are up to date.")
            return 0
        cli_chooser = _prompt_core_variant_cli if (sys.stdin.isatty() and sys.stdout.isatty()) else None
        failures = 0
        for item in updates:
            if not install_or_update_core(item.remote, item.installed, choose_core_fn=cli_chooser):
                failures += 1
        return 1 if failures else 0

    try:
        launch_gui()
        return 0
    except Exception as exc:
        print(f"Could not launch GUI: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())