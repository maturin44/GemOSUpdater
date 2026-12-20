#!/usr/bin/env python3
"""
GemOS Updater (Point-and-Click GUI & CLI)
Place this script or its built .exe in the root directory of your microSD card.
- Manages Game Bub FPGA cores inside ./cores/<CoreId>/ using https://cores.gamebub.net/
- Scrapes GemOS RAW (GBAR ARGB1555) ROM box art into ./art/<system>/<rom>.raw
- Caches GemOS Libretro .cht cheat files into ./cheats/<system>/<rom>.cht via No-Intro CRC32
"""

from __future__ import annotations

import argparse
import array
from collections import deque
import concurrent.futures
import datetime
import gzip
import html.parser
import http.client
import io
import json
import os
import re
import shutil
import ssl
import struct
import sys
import tarfile
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
import zipfile
import zlib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

try:
    from PIL import Image as _PIL_Image
except ImportError:  # pragma: no cover - optional when running from source without Pillow
    _PIL_Image = None

__version__ = "1.3.1"

DIRECTORY_URL = "https://cores.gamebub.net/"
USER_AGENT = f"GemOSUpdater/{__version__} (+https://cores.gamebub.net/)"
MAX_DOWNLOAD_BYTES = 128 * 1024 * 1024  # 128 MiB safety cap
MAX_ART_DOWNLOAD_BYTES = 16 * 1024 * 1024  # 16 MiB safety cap per box art image
MAX_CHEAT_DOWNLOAD_BYTES = 4 * 1024 * 1024  # 4 MiB safety cap per .cht cheat file
ARCHIVE_EXTS = (".zip", ".tar.gz", ".tgz", ".tar", ".tar.bz2", ".tar.xz", ".7z")
_IGNORED_ARCHIVE_DIRS = {"__macosx", ".git"}
_TRACKED_CELL_FIELD_CLASSES = {"core-name", "core-desc", "core-id"}
_PLACEHOLDER_VALUES = {"-", "—", "–", "n/a", "none", "unknown"}

_CORE_ID_VALID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_CORE_ID_FIND_RE = re.compile(r"\b([A-Za-z][A-Za-z0-9_-]*\.[A-Za-z0-9_-]+)\b")
_DATE_RE = re.compile(r"\b(\d{4}-\d{2}-\d{2})\b")
_DATE_FULL_RE = re.compile(r"\d{4}-\d{2}-\d{2}")
_VERSION_FULL_RE = re.compile(r"(?:[vV]\d+(?:\.\d+)*|\d+(?:\.\d+)+)(?:[-+][A-Za-z0-9._-]+)?")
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
ART_DIR = SCRIPT_DIR / "art"
CHEATS_DIR = SCRIPT_DIR / "cheats"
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
        self.current_cell_is_header = False
        self.current_cell_classes: set[str] = set()
        self.current_cell_parts: list[str] = []
        self.current_cell_links: list[str] = []
        self.current_cell_fields: dict[str, list[str]] = {}
        self._cell_class_stack: list[tuple[str, set[str]]] = []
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
        tag_classes = {c.lower() for c in attr_map.get("class", "").split() if c}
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
            self.current_cell_is_header = low_tag == "th"
            self.current_cell_classes = tag_classes
            self.current_cell_parts = []
            self.current_cell_links = []
            self.current_cell_fields = {}
            self._cell_class_stack = []
        elif self.in_cell:
            tracked = tag_classes & _TRACKED_CELL_FIELD_CLASSES
            if tracked:
                self._cell_class_stack.append((low_tag, tracked))
            if low_tag in self.BLOCK_TAGS:
                self._push_line_break()

    def handle_endtag(self, tag: str) -> None:
        low_tag = tag.lower()
        if low_tag == "script":
            self._in_script = False
        elif low_tag in ("td", "th") and self.in_cell:
            raw_joined = "".join(self.current_cell_parts)
            lines = [
                " ".join(line.split()).strip()
                for line in raw_joined.splitlines()
            ]
            lines = [ln for ln in lines if ln]
            flat_text = " ".join(lines).strip()
            fields = {
                cls: " ".join("".join(parts).split()).strip()
                for cls, parts in self.current_cell_fields.items()
                if "".join(parts).strip()
            }
            self.current_row.append({
                "text": flat_text,
                "lines": lines,
                "links": list(self.current_cell_links),
                "is_header": self.current_cell_is_header,
                "classes": set(self.current_cell_classes),
                "fields": fields,
            })
            self.in_cell = False
            self._cell_class_stack = []
        elif self.in_cell:
            if low_tag in self.BLOCK_TAGS:
                self._push_line_break()
            for idx in range(len(self._cell_class_stack) - 1, -1, -1):
                if self._cell_class_stack[idx][0] == low_tag:
                    del self._cell_class_stack[idx]
                    break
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
            for _tag, classes in self._cell_class_stack:
                for cls in classes:
                    self.current_cell_fields.setdefault(cls, []).append(data)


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


def _clean_version_text(text: str) -> str:
    """Normalizes a version string from a table cell, returning empty string for placeholders."""
    val = (text or "").strip()
    if not val or val.lower() in _PLACEHOLDER_VALUES:
        return ""
    return re.sub(r"^[vV](?=\d)", "", val)


def _detect_header_columns(row: list[dict[str, Any]]) -> dict[str, int] | None:
    """Returns a column-role map if row is a table header row, otherwise None."""
    if not row:
        return None
    header_aliases = {
        "core": "core",
        "name": "core",
        "core id": "core_id",
        "id": "core_id",
        "author": "author",
        "authors": "author",
        "creator": "author",
        "maintainer": "author",
        "developer": "author",
        "version": "version",
        "ver": "version",
        "latest": "version",
        "latest version": "version",
        "release": "version",
        "date": "date",
        "updated": "date",
        "last updated": "date",
        "release date": "date",
        "released": "date",
        "download": "actions",
        "links": "actions",
        "actions": "actions",
    }
    detected: dict[str, int] = {}
    for idx, cell in enumerate(row):
        label = cell.get("text", "").strip().lower()
        role = header_aliases.get(label)
        if not role:
            classes = cell.get("classes", set())
            for cls_name, cls_role in (
                ("col-core", "core"),
                ("col-author", "author"),
                ("col-version", "version"),
                ("col-date", "date"),
                ("col-actions", "actions"),
            ):
                if cls_name in classes:
                    role = cls_role
                    break
        if role and role not in detected:
            detected[role] = idx

    all_th = all(cell.get("is_header") for cell in row)
    if all_th:
        return detected
    if len(detected) >= 2 and "version" in detected and not any(
        _CORE_ID_FIND_RE.search(cell.get("text", "")) for cell in row
    ):
        return detected
    return None


def _extract_row_core_id(
    row: list[dict[str, Any]],
    role_to_idx: dict[str, int],
    joined: str,
) -> str | None:
    """Extracts the core ID from semantic HTML fields, a dedicated ID column, standalone lines, or fallback regex."""
    for cell in row:
        cid = cell.get("fields", {}).get("core-id", "").strip()
        if cid and is_valid_core_id(cid):
            return cid

    cid_idx = role_to_idx.get("core_id")
    if cid_idx is not None and 0 <= cid_idx < len(row):
        cid = row[cid_idx].get("text", "").strip()
        if cid and is_valid_core_id(cid):
            return cid

    core_idx = role_to_idx.get("core", 0)
    if 0 <= core_idx < len(row):
        for line in row[core_idx].get("lines", []):
            cand = line.strip()
            if (
                "." in cand
                and is_valid_core_id(cand)
                and _CORE_ID_FIND_RE.fullmatch(cand)
                and not _VERSION_FULL_RE.fullmatch(cand)
            ):
                return cand

    id_match = None
    for m in _CORE_ID_FIND_RE.finditer(joined):
        candidate = m.group(1)
        left, right = candidate.split(".", 1)
        if left and right and not right.isdigit():
            id_match = m
            break
        if left and right and not id_match:
            id_match = m

    if id_match:
        cid = id_match.group(1)
        if is_valid_core_id(cid):
            return cid
    return None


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
    col_map: dict[str, int] = {}
    for row in parser.rows:
        header_cols = _detect_header_columns(row)
        if header_cols is not None:
            col_map = header_cols
            continue

        cells = [c["text"] for c in row]
        row_links = [lnk for c in row for lnk in c["links"]]
        joined = " | ".join(cells)

        lower_joined = joined.lower()
        if "core id" in lower_joined and "version" in lower_joined:
            continue

        role_to_idx = dict(col_map)
        for idx, cell in enumerate(row):
            classes = cell.get("classes", set())
            for cls_name, cls_role in (
                ("col-core", "core"),
                ("col-author", "author"),
                ("col-version", "version"),
                ("col-date", "date"),
                ("col-actions", "actions"),
            ):
                if cls_name in classes:
                    role_to_idx[cls_role] = idx

        core_id = _extract_row_core_id(row, role_to_idx, joined)
        if not core_id:
            continue

        core_idx = role_to_idx.get("core", 0)
        core_cell = row[core_idx] if 0 <= core_idx < len(row) else {"text": core_id, "lines": [core_id], "fields": {}}
        fields = core_cell.get("fields", {})
        if fields.get("core-name"):
            name = fields["core-name"]
            description = fields.get("core-desc") or "FPGA core for Game Bub."
        else:
            name, description = _split_title_and_description_from_lines(
                core_cell.get("lines", []),
                core_cell.get("text", core_id),
                core_id,
            )

        author = ""
        version = ""
        updated_date = ""

        author_idx = role_to_idx.get("author")
        if author_idx is not None and 0 <= author_idx < len(cells):
            cand_author = cells[author_idx].strip()
            if cand_author and cand_author.lower() not in _PLACEHOLDER_VALUES:
                author = cand_author

        version_idx = role_to_idx.get("version")
        if version_idx is not None and 0 <= version_idx < len(cells):
            version = _clean_version_text(cells[version_idx])

        date_idx = role_to_idx.get("date")
        if date_idx is not None and 0 <= date_idx < len(cells):
            m_date = _DATE_RE.search(cells[date_idx])
            if m_date:
                updated_date = m_date.group(1)

        assigned_indices = set(role_to_idx.values())
        assigned_indices.add(core_idx)
        for idx, cell_text in enumerate(cells):
            if idx in assigned_indices:
                continue
            c_clean = cell_text.strip()
            if not c_clean or c_clean == core_id or c_clean.lower() in _PLACEHOLDER_VALUES:
                continue
            if _DATE_FULL_RE.fullmatch(c_clean) and not updated_date:
                updated_date = c_clean
            elif _VERSION_FULL_RE.fullmatch(c_clean) and not version:
                version = _clean_version_text(c_clean)
            elif idx == 1 and not author and "author" not in role_to_idx:
                author = c_clean

        if not author:
            author = core_id.split(".", 1)[0] if "." in core_id else ""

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


def _resolve_extracted_core_root(staging_dir: Path, core_id: str) -> Path:
    """Finds the actual core folder (containing at least .bit and .json) inside an extracted archive.

    Prioritizes valid core folders inside a 'cores' directory (shallowest first) so that
    unrelated source code, documentation, licenses, firmware images, or sibling cores are
    discarded. Falls back to valid core folders elsewhere in the archive when no 'cores'
    directory is present. Raises RuntimeError if no valid core folder is found.
    """
    candidates = _find_valid_core_dirs(staging_dir)
    if not candidates:
        raise RuntimeError(
            f"No valid core folder (containing at least a .bit and .json file) found in archive for '{core_id}'"
        )

    lower_id = core_id.lower()
    short_name_lower = core_id.split(".", 1)[-1].lower() if "." in core_id else lower_id

    def _score(d: Path) -> tuple[bool, tuple[int, ...], tuple[str, ...]]:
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
        rank = (
            1 if explicit_mismatch else 0,
            cores_priority,
            cores_idx,
            meta_match,
            name_match,
            0 if has_core_json else 1,
            len(rel_parts),
        )
        return explicit_mismatch, rank, rel_parts

    scored = [(d, *_score(d)) for d in candidates]

    if len(scored) > 1 and all(explicit_mismatch for _, explicit_mismatch, _, _ in scored):
        distinct_ids = {(_read_core_json_id(d) or d.name).lower() for d, _, _, _ in scored}
        if len(distinct_ids) > 1:
            raise RuntimeError(
                f"Archive contains multiple cores ({', '.join(sorted(distinct_ids))}), "
                f"none matching '{core_id}'"
            )

    scored.sort(key=lambda item: (item[2], item[3]))
    return scored[0][0]


_CORE_COPY_IGNORE_NAMES = {"__MACOSX", ".DS_Store"}


def _is_ignored_core_entry(name: str) -> bool:
    return name in _CORE_COPY_IGNORE_NAMES or name.startswith("._")


def _replace_dir_atomically(source_root: Path, target_dir: Path) -> None:
    """Installs or updates target_dir from source_root with rollback on error.

    When target_dir already exists, updates files in-place without deleting the
    folder so user-placed BIOS/data files remain intact, while removing any
    stale .bit bitstreams so renamed bitstreams never leave duplicates behind.
    """
    ignore_fn = shutil.ignore_patterns("__MACOSX", ".DS_Store", "._*")
    backup_dir = target_dir.parent / f".tmp_backup_{target_dir.name}"
    if backup_dir.exists():
        shutil.rmtree(backup_dir)

    if not target_dir.exists():
        try:
            shutil.copytree(source_root, target_dir, ignore=ignore_fn)
        except Exception:
            if target_dir.exists():
                shutil.rmtree(target_dir, ignore_errors=True)
            raise
        return

    if not target_dir.is_dir():
        shutil.move(str(target_dir), str(backup_dir))
        try:
            shutil.copytree(source_root, target_dir, ignore=ignore_fn)
        except Exception:
            if target_dir.exists():
                shutil.rmtree(target_dir, ignore_errors=True)
            if backup_dir.exists():
                shutil.move(str(backup_dir), str(target_dir))
            raise
        else:
            if backup_dir.exists():
                shutil.rmtree(backup_dir, ignore_errors=True)
        return

    # Collect incoming relative file and directory paths from source_root (skipping ignored metadata)
    incoming_files: list[Path] = []
    incoming_dirs: list[Path] = []
    for root_str, dirnames, filenames in os.walk(source_root):
        dirnames[:] = [d for d in dirnames if not _is_ignored_core_entry(d)]
        rel_dir = Path(root_str).relative_to(source_root)
        if rel_dir != Path("."):
            incoming_dirs.append(rel_dir)
        for fname in filenames:
            if _is_ignored_core_entry(fname):
                continue
            incoming_files.append(rel_dir / fname if rel_dir != Path(".") else Path(fname))

    # Track pre-existing directories so rollback only removes directories created by this update
    preexisting_dirs = {rel for rel in incoming_dirs if (target_dir / rel).is_dir()}

    # Identify all existing .bit bitstreams in target_dir so renamed bitstreams never leave duplicates
    stale_bit_rels: list[Path] = [
        p.relative_to(target_dir)
        for p in target_dir.rglob("*")
        if not p.is_symlink() and p.is_file() and p.suffix.lower() == ".bit"
    ]

    backed_up: list[tuple[Path, Path]] = []
    backed_up_set: set[Path] = set()

    def _backup_entry(orig_path: Path) -> None:
        if orig_path in backed_up_set or not os.path.lexists(orig_path):
            return
        backup_dir.mkdir(parents=True, exist_ok=True)
        bak_path = backup_dir / str(len(backed_up))
        shutil.move(str(orig_path), str(bak_path))
        backed_up.append((orig_path, bak_path))
        backed_up_set.add(orig_path)

    try:
        # 1. Remove/backup stale .bit files first
        for rel in stale_bit_rels:
            _backup_entry(target_dir / rel)

        # 2. Backup existing non-dir entries that conflict with incoming subdirectories
        for rel in incoming_dirs:
            dst_dir = target_dir / rel
            if os.path.lexists(dst_dir) and not dst_dir.is_dir():
                _backup_entry(dst_dir)

        # 3. Backup existing files/dirs that will be overwritten by incoming files
        for rel in incoming_files:
            dst_file = target_dir / rel
            if os.path.lexists(dst_file):
                _backup_entry(dst_file)

        # 4. Overlay all new core files in-place into the existing folder
        shutil.copytree(
            source_root,
            target_dir,
            ignore=ignore_fn,
            dirs_exist_ok=True,
        )
    except Exception:
        # Remove any files written by this failed attempt
        for rel in incoming_files:
            dst_file = target_dir / rel
            if os.path.lexists(dst_file) and (dst_file.is_file() or dst_file.is_symlink()):
                try:
                    dst_file.unlink()
                except OSError:
                    pass
        # Prune any newly created empty directories bottom-up
        for rel in sorted(incoming_dirs, key=lambda p: len(p.parts), reverse=True):
            if rel in preexisting_dirs:
                continue
            dst_dir = target_dir / rel
            if dst_dir.is_dir():
                try:
                    dst_dir.rmdir()
                except OSError:
                    pass
        # Restore backed-up entries in reverse order (restores parent dirs before nested files)
        for orig_path, bak_path in reversed(backed_up):
            if os.path.lexists(bak_path):
                orig_path.parent.mkdir(parents=True, exist_ok=True)
                if os.path.lexists(orig_path):
                    if orig_path.is_dir() and not orig_path.is_symlink():
                        shutil.rmtree(orig_path, ignore_errors=True)
                    else:
                        orig_path.unlink(missing_ok=True)
                shutil.move(str(bak_path), str(orig_path))
        if backup_dir.exists():
            shutil.rmtree(backup_dir, ignore_errors=True)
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
        source_root = _resolve_extracted_core_root(staging_dir, remote.core_id)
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


# ---------------------------------------------------------------------------
# GemOS Box Art Scraper (exact GBAR ARGB1555 RAW format + dual-source engine)
# ---------------------------------------------------------------------------

GBAR_MAGIC = b"GBAR"
GBAR_TARGET_W = 140
GBAR_TARGET_H = 140
LAUNCHBOX_INDEX_REPO = "maturin44/GemOS"
LAUNCHBOX_IMAGE_CDN = "https://images.launchbox-app.com/"
LIBRETRO_RAW_BASE = "https://raw.githubusercontent.com/libretro-thumbnails/"
LIBRETRO_CDN_BASE = "https://cdn.jsdelivr.net/gh/libretro-thumbnails/"
LIBRETRO_API_BASE = "https://api.github.com/repos/libretro-thumbnails/"

_R5_LUT = tuple(0x8000 | ((v & 0xF8) << 7) for v in range(256))
_G5_LUT = tuple((v & 0xF8) << 2 for v in range(256))
_B5_LUT = tuple((v & 0xF8) >> 3 for v in range(256))

_BOXART_SKIP_DIRS = {
    "art",
    "cores",
    "cheats",
    "saves",
    "bios",
    "system",
    "system volume information",
    "$recycle.bin",
    "__macosx",
    ".git",
    ".gemos",
    ".trashes",
    ".spotlight-v100",
    ".fseventsd",
}

_ROMAN_NUMERAL_MAP = {
    "v": "5",
    "x": "10",
    "ii": "2",
    "iii": "3",
    "iv": "4",
    "vi": "6",
    "vii": "7",
    "viii": "8",
    "ix": "9",
}
_STOP_WORDS = {"the", "and", "a", "an"}
_NOISE_WORDS = {"modretro", "romhack", "homebrew"}
_VERSION_KEYWORDS = {"ver", "rev", "build", "version", "revision"}
_LIBRETRO_BAD_CHARS = set('&*/:`<>?\\|"')
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"
_JPEG_MAGIC = b"\xff\xd8\xff"


@dataclass(frozen=True)
class BoxArtSystem:
    key: str
    label: str
    libretro_repo: str
    extensions: tuple[str, ...]


BOXART_SYSTEMS: tuple[BoxArtSystem, ...] = (
    BoxArtSystem("gb", "GB", "Nintendo_-_Game_Boy", (".gb",)),
    BoxArtSystem("gbc", "GBC", "Nintendo_-_Game_Boy_Color", (".gbc",)),
    BoxArtSystem("gba", "GBA", "Nintendo_-_Game_Boy_Advance", (".gba",)),
    BoxArtSystem("nes", "NES", "Nintendo_-_Nintendo_Entertainment_System", (".nes", ".fds", ".nsf")),
    BoxArtSystem("snes", "SNES", "Nintendo_-_Super_Nintendo_Entertainment_System", (".sfc", ".smc")),
    BoxArtSystem("n64", "N64", "Nintendo_-_Nintendo_64", (".n64", ".z64", ".v64")),
    BoxArtSystem("md", "MegaDrive", "Sega_-_Mega_Drive_-_Genesis", (".md", ".gen")),
)
BOXART_SYSTEM_BY_KEY: dict[str, BoxArtSystem] = {s.key: s for s in BOXART_SYSTEMS}
_EXT_TO_BOXART_SYSTEM: dict[str, BoxArtSystem] = {
    ext: sys_info for sys_info in BOXART_SYSTEMS for ext in sys_info.extensions
}


@dataclass(frozen=True)
class RomArtJob:
    system: BoxArtSystem
    rom_path: Path
    rom_stem: str
    art_path: Path
    already_cached: bool


@dataclass
class ScrapeStats:
    total: int = 0
    processed: int = 0
    found_libretro: int = 0
    found_launchbox: int = 0
    skipped_cached: int = 0
    not_found: int = 0
    errors: int = 0
    cancelled: bool = False
    elapsed_sec: float = 0.0
    missing_items: list[tuple[str, str]] = field(default_factory=list)
    error_items: list[tuple[str, str, str]] = field(default_factory=list)

    @property
    def found_total(self) -> int:
        return self.found_libretro + self.found_launchbox

    def snapshot(self) -> ScrapeStats:
        """Returns a lightweight copy of counters for thread-safe UI progress updates."""
        return ScrapeStats(
            total=self.total,
            processed=self.processed,
            found_libretro=self.found_libretro,
            found_launchbox=self.found_launchbox,
            skipped_cached=self.skipped_cached,
            not_found=self.not_found,
            errors=self.errors,
            cancelled=self.cancelled,
            elapsed_sec=self.elapsed_sec,
        )


def format_scrape_recap(stats: ScrapeStats) -> list[str]:
    """Formats a clean end-of-run recap of missing box art and errors for review."""
    missing = sorted(stats.missing_items, key=lambda x: (x[0].casefold(), x[1].casefold()))
    errors = sorted(stats.error_items, key=lambda x: (x[0].casefold(), x[1].casefold()))
    if not missing and not errors:
        return []

    err_word = "error" if len(errors) == 1 else "errors"
    lines = [
        "",
        "============================================================",
        f"SCRAPE RECAP ({len(missing):,} missing art, {len(errors):,} {err_word})",
        "============================================================",
    ]
    if missing:
        lines.append(f"Missing Box Art ({len(missing):,}):")
        for sys_label, rom_stem in missing:
            lines.append(f"  - [{sys_label}] {rom_stem}")
    if errors:
        if missing:
            lines.append("")
        lines.append(f"Errors ({len(errors):,}):")
        for sys_label, rom_stem, detail in errors:
            lines.append(f"  - [{sys_label}] {rom_stem}: {detail}")
    lines.append("============================================================")
    return lines


def has_pillow() -> bool:
    """Returns True if Pillow (PIL.Image) is available for decoding and resizing box art."""
    if _PIL_Image is not None:
        return True
    try:
        from PIL import Image  # noqa: F401
        return True
    except ImportError:
        return False


def has_megadrive_bin_header(rom_path: Path) -> bool:
    """Checks offset 0x100..0x10F for 'SEGA' (matching GemOS RomIndex::has_megadrive_bin_header)."""
    try:
        with rom_path.open("rb") as fh:
            fh.seek(0x100)
            hdr = fh.read(16)
        return len(hdr) == 16 and b"sega" in hdr.lower()
    except OSError:
        return False


def detect_boxart_system(rom_path: Path) -> BoxArtSystem | None:
    """Detects the GemOS system type for a ROM file, or None if unsupported."""
    ext = rom_path.suffix.lower()
    if not ext:
        return None
    direct = _EXT_TO_BOXART_SYSTEM.get(ext)
    if direct is not None:
        return direct
    if ext == ".bin" and has_megadrive_bin_header(rom_path):
        return BOXART_SYSTEM_BY_KEY["md"]
    return None


def art_path_for_rom(art_root: Path, system: BoxArtSystem, rom_stem: str) -> Path:
    """Returns <art_root>/<sys_key>/<rom_stem>.raw (exact GemOS BoxArtScraper::art_path_for layout)."""
    return art_root / system.key / f"{rom_stem}.raw"


def scan_roms_for_boxart(
    targets: list[Path],
    art_root: Path,
    allowed_systems: set[str] | None = None,
    recursive: bool = True,
) -> list[RomArtJob]:
    """Scans one or more folders (or the entire SD card) for GemOS-supported ROMs."""
    jobs: list[RomArtJob] = []
    seen_keys: set[tuple[str, str]] = set()
    try:
        art_root_resolved = art_root.resolve()
    except OSError:
        art_root_resolved = art_root

    def _consider_file(fpath: Path) -> None:
        name = fpath.name
        if not name or name.startswith(".") or name.startswith("._"):
            return
        sys_info = detect_boxart_system(fpath)
        if sys_info is None:
            return
        if allowed_systems is not None and sys_info.key not in allowed_systems:
            return
        rom_stem = fpath.stem
        if not rom_stem:
            return
        dedupe_key = (sys_info.key, rom_stem.casefold())
        if dedupe_key in seen_keys:
            return
        seen_keys.add(dedupe_key)
        out_path = art_path_for_rom(art_root, sys_info, rom_stem)
        try:
            cached = out_path.is_file() and out_path.stat().st_size >= 8
        except OSError:
            cached = False
        jobs.append(RomArtJob(sys_info, fpath, rom_stem, out_path, cached))

    for target in targets:
        if not target.exists():
            continue
        if target.is_file():
            _consider_file(target)
            continue
        if not target.is_dir():
            continue

        if not recursive:
            try:
                entries = sorted(target.iterdir(), key=lambda p: p.name.casefold())
            except OSError:
                continue
            for entry in entries:
                if entry.is_file():
                    _consider_file(entry)
            continue

        for root_str, dirnames, filenames in os.walk(target):
            cur = Path(root_str)
            filtered_dirs: list[str] = []
            for dname in sorted(dirnames, key=str.casefold):
                low = dname.lower()
                if dname.startswith(".") or low in _BOXART_SKIP_DIRS:
                    continue
                child = cur / dname
                try:
                    if child.resolve() == art_root_resolved:
                        continue
                except OSError:
                    pass
                filtered_dirs.append(dname)
            dirnames[:] = filtered_dirs

            for fname in sorted(filenames, key=str.casefold):
                _consider_file(cur / fname)

    jobs.sort(key=lambda j: (j.system.key, j.rom_stem.casefold()))
    return jobs


def encode_image_to_gbar_bytes(
    img_bytes: bytes,
    target_w: int = GBAR_TARGET_W,
    target_h: int = GBAR_TARGET_H,
) -> tuple[bytes, int, int]:
    """Decodes PNG/JPEG/WebP bytes and encodes to GemOS GBAR (8-byte header + ARGB1555 LE pixels)."""
    image_mod = _PIL_Image
    if image_mod is None:
        from PIL import Image as image_mod

    with image_mod.open(io.BytesIO(img_bytes)) as raw_img:
        src_w, src_h = raw_img.size
        if src_w <= 0 or src_h <= 0 or src_w > 8192 or src_h > 8192:
            raise ValueError(f"Unsupported image dimensions: {src_w}x{src_h}")

        has_alpha = raw_img.mode in ("RGBA", "LA") or (
            raw_img.mode == "P" and "transparency" in raw_img.info
        )
        if has_alpha:
            rgba = raw_img.convert("RGBA")
            bg = image_mod.new("RGBA", rgba.size, (0, 0, 0, 255))
            rgb = image_mod.alpha_composite(bg, rgba).convert("RGB")
        else:
            rgb = raw_img.convert("RGB")

        scale = min(float(target_w) / src_w, float(target_h) / src_h)
        dst_w = max(1, min(target_w, round(src_w * scale)))
        dst_h = max(1, min(target_h, round(src_h * scale)))

        if (dst_w, dst_h) != (src_w, src_h):
            resample = getattr(getattr(image_mod, "Resampling", image_mod), "LANCZOS")
            rgb = rgb.resize((dst_w, dst_h), resample)

        rgb_bytes = rgb.tobytes()

    r_lut = _R5_LUT
    g_lut = _G5_LUT
    b_lut = _B5_LUT
    pixels = array.array(
        "H",
        (r_lut[r] | g_lut[g] | b_lut[b] for r, g, b in zip(rgb_bytes[0::3], rgb_bytes[1::3], rgb_bytes[2::3])),
    )
    if sys.byteorder != "little":
        pixels.byteswap()

    header = struct.pack("<4sHH", GBAR_MAGIC, dst_w, dst_h)
    return header + pixels.tobytes(), dst_w, dst_h


def save_gbar_atomic(gbar_bytes: bytes, out_path: Path) -> None:
    """Atomically writes a GBAR .raw file into <art_root>/<sys>/<stem>.raw."""
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.parent / f".tmp_{out_path.name}.{threading.get_ident()}"
    try:
        tmp_path.write_bytes(gbar_bytes)
        os.replace(tmp_path, out_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def _sanitize_libretro_name(name: str) -> str:
    return "".join("_" if ch in _LIBRETRO_BAD_CHARS else ch for ch in name)


def _strip_rom_tags(name: str) -> str:
    out_chars: list[str] = []
    depth_p = 0
    depth_b = 0
    for ch in name:
        if ch == "(":
            depth_p += 1
        elif ch == ")":
            if depth_p > 0:
                depth_p -= 1
        elif ch == "[":
            depth_b += 1
        elif ch == "]":
            if depth_b > 0:
                depth_b -= 1
        elif depth_p == 0 and depth_b == 0:
            out_chars.append(" " if ch == "_" else ch)
    return " ".join("".join(out_chars).split())


def _shift_leading_article(name: str) -> str:
    for art in ("The ", "A ", "An "):
        if len(name) > len(art) and name[: len(art)].lower() == art.lower():
            rest = name[len(art) :]
            word = art[:-1]
            sep = rest.find(" - ")
            if sep != -1:
                return f"{rest[:sep]}, {word}{rest[sep:]}"
            return f"{rest}, {word}"
    return ""


def _libretro_url_encode(name: str) -> str:
    return urllib.parse.quote(name, safe="-_.~(),")


def _is_dotted_version(token: str) -> bool:
    i = 1 if token.startswith("v") else 0
    n = len(token)
    d0 = i
    while i < n and token[i].isdigit():
        i += 1
    if i == d0 or i >= n or token[i] != ".":
        return False
    dots = 0
    while i < n and token[i] == ".":
        i += 1
        dn = i
        while i < n and token[i].isdigit():
            i += 1
        if i == dn:
            return False
        dots += 1
    if dots == 0:
        return False
    tail = 0
    while i < n and token[i].isalpha():
        i += 1
        tail += 1
    return i == n and tail <= 2


def _is_prefixed_version(raw_token: str) -> bool:
    # Preserve uppercase V + single digit (e.g. "Micro Machines V3", "V8") as real title sequel/edition tokens.
    if len(raw_token) == 2 and raw_token[0] == "V" and raw_token[1].isdigit():
        return False
    token = raw_token.lower()
    if len(token) >= 2 and token[0] == "v" and token[1].isdigit():
        i = 1
    elif len(token) >= 4 and token.startswith("rev") and token[3].isdigit():
        i = 3
    elif len(token) >= 3 and token.startswith("rc") and token[2].isdigit():
        i = 2
    else:
        return False
    n = len(token)
    while i < n and token[i].isdigit():
        i += 1
    tail = 0
    while i < n and token[i].isalpha():
        i += 1
        tail += 1
    return i == n and tail <= 1


_UNDERSCORE_VER_RE = re.compile(r"(?<![A-Za-z0-9])[vV]\d+(?:_\d+)+(?![A-Za-z0-9])")
# Join hyphenated single-letter 'A-' prefixes ("A-mazing Tater" -> "Amazing Tater", "A-Train" -> "ATrain")
# so they are not dropped as the standalone English article 'a'.
_HYPHEN_A_PREFIX_RE = re.compile(r"(?<![A-Za-z0-9])([Aa])-(?=[A-Za-z])")
_BRAND_POSSESSIVE_RE = re.compile(r"^([A-Za-z0-9 .&-]{2,34})'s\s+(.+)$")
_KNOWN_BRAND_PREFIXES = {
    "disney", "marvel", "nintendo", "sega", "capcom", "konami", "namco",
    "atlus", "mattel", "hasbro", "scholastic", "nickelodeon", "dreamworks",
}
_BUILD_EDITION_SUFFIXES = {"gold", "deluxe", "final", "redux", "plus", "demo", "beta", "rev", "edition"}
_LIGATURE_MAP = {
    "\u00df": "ss",  # ß
    "\u00c6": "ae",  # Æ
    "\u00e6": "ae",  # æ
    "\u0152": "oe",  # Œ
    "\u0153": "oe",  # œ
}


def _tokenize_title(src: str) -> tuple[tuple[str, ...], str]:
    """Python port of GemOS v1.2.6 core::title_match::tokenize_title_stack (with underscore version & hyphenated A- cleanup)."""
    src = _UNDERSCORE_VER_RE.sub(" ", src)
    src = _HYPHEN_A_PREFIX_RE.sub(r"\1", src)
    clean_chars: list[str] = []
    depth_p = 0
    depth_b = 0

    for ch in src:
        if ch == "(":
            depth_p += 1
            clean_chars.append(" ")
            continue
        if ch == ")":
            if depth_p > 0:
                depth_p -= 1
            continue
        if ch == "[":
            depth_b += 1
            clean_chars.append(" ")
            continue
        if ch == "]":
            if depth_b > 0:
                depth_b -= 1
            continue
        if depth_p > 0 or depth_b > 0:
            continue

        if ch in ("'", "\u2018", "\u2019"):
            continue
        if ch in ("\u00ae", "\u00a9", "\u2122"):
            clean_chars.append(" ")
            continue
        if ch == ".":
            clean_chars.append(".")
            continue
        if ch.isascii():
            if ch.isalnum():
                clean_chars.append(ch)
            else:
                clean_chars.append(" ")
        else:
            lig = _LIGATURE_MAP.get(ch)
            if lig is not None:
                clean_chars.append(lig)
                continue
            folded = "".join(
                c for c in unicodedata.normalize("NFKD", ch) if not unicodedata.combining(c)
            )
            emitted = False
            for fc in folded:
                if fc.isascii() and fc.isalnum():
                    clean_chars.append(fc.lower())
                    emitted = True
            if not emitted:
                clean_chars.append(" ")

    clean_str = "".join(clean_chars)
    tokens: list[str] = []

    def _emit_subtok(raw_sub: str) -> None:
        if not raw_sub or len(tokens) >= 24:
            return
        sub = raw_sub.lower()
        if sub in _STOP_WORDS or sub in _NOISE_WORDS:
            return
        if tokens and _is_prefixed_version(raw_sub):
            return
        if tokens and sub[0].isdigit() and tokens[-1] in _VERSION_KEYWORDS:
            tokens.pop()
            return
        mapped = _ROMAN_NUMERAL_MAP.get(sub)
        tokens.append(mapped if mapped is not None else sub)

    for chunk in clean_str.split():
        chunk = chunk.strip(".")
        if not chunk:
            continue
        if tokens and _is_dotted_version(chunk.lower()):
            if tokens[-1] in _VERSION_KEYWORDS:
                tokens.pop()
            continue
        for sub in chunk.split("."):
            if sub:
                _emit_subtok(sub)

    if not tokens:
        fallback = "".join(ch.lower() for ch in clean_str if ch.isalnum())
        if fallback:
            tokens.append(fallback)

    tok_tuple = tuple(tokens)
    return tok_tuple, "".join(tok_tuple)


def _extract_title_variants(name: str) -> tuple[tuple[str, ...], str, bool, str]:
    """Extracts main title tokens/compact (before ' - ' or ': ') and optional unbranded compact key."""
    base = _strip_rom_tags(name)
    has_subtitle = False
    main_raw = base
    if " - " in base:
        main_raw = base.split(" - ", 1)[0].strip()
        has_subtitle = True
    elif ": " in base:
        main_raw = base.split(": ", 1)[0].strip()
        has_subtitle = True

    main_toks, main_compact = _tokenize_title(main_raw) if main_raw else ((), "")

    unbrand_compact = ""
    m = _BRAND_POSSESSIVE_RE.match(main_raw)
    if m:
        owner = m.group(1).strip()
        rest = m.group(2).strip()
        owner_words = [w for w in re.split(r"[\s.&-]+", owner.lower()) if w]
        if rest and (len(owner_words) >= 2 or (len(owner_words) == 1 and owner_words[0] in _KNOWN_BRAND_PREFIXES)):
            _, uc = _tokenize_title(rest)
            if len(uc) >= 5:
                unbrand_compact = uc

    return main_toks, main_compact, has_subtitle, unbrand_compact


def _is_sequel_number_token(toks: tuple[str, ...], idx: int) -> bool:
    """Returns True for numeric/alphanumeric sequel/year tokens (2, 95, v3, x2, 3d) and 'I' in 'I & II'."""
    tok = toks[idx]
    if any(ch.isdigit() for ch in tok):
        return True
    if tok == "i" and idx + 1 < len(toks) and toks[idx + 1] in ("2", "3"):
        return True
    return False


def _has_sequel_digit_mismatch(
    q_toks: tuple[str, ...],
    c_toks: tuple[str, ...],
    q_used: int,
    c_used: int,
) -> bool:
    """Returns True if either side has an unmatched sequel/edition/year/compilation number token."""
    for qi in range(len(q_toks)):
        if not (q_used & (1 << qi)) and _is_sequel_number_token(q_toks, qi):
            return True
    for ci in range(len(c_toks)):
        if not (c_used & (1 << ci)) and _is_sequel_number_token(c_toks, ci):
            return True
    return False


def _has_disallowed_extra_digits(extra_toks: tuple[str, ...]) -> bool:
    """Returns True if extra trailing tokens contain digits other than compilation tags like '2 in 1'."""
    i = 0
    n = len(extra_toks)
    while i < n:
        tok = extra_toks[i]
        if tok.isdigit() and i + 2 < n and extra_toks[i + 1] == "in" and extra_toks[i + 2] == "1":
            i += 3
            continue
        if any(ch.isdigit() for ch in tok):
            return True
        i += 1
    return False


def _score_title_tokens(
    q_toks: tuple[str, ...],
    q_compact: str,
    c_toks: tuple[str, ...],
    c_compact: str,
    extra_penalty_step: int,
    extra_penalty_cap: int,
    c_main_toks: tuple[str, ...] = (),
    c_main_compact: str = "",
    c_has_subtitle: bool = False,
    c_unbrand_compact: str = "",
) -> int:
    """GemOS token-overlap scoring + sequel-number penalties + subtitle/possessive/compound fallbacks."""
    if not q_toks or not c_toks:
        return 0
    compact_exact = len(q_compact) >= 2 and q_compact == c_compact

    matched = 0
    fuzzy_stem_matches = 0
    q_used = 0
    c_used = 0
    for qi, qt in enumerate(q_toks):
        for ci, ct in enumerate(c_toks):
            if c_used & (1 << ci):
                continue
            if qt == ct:
                q_used |= 1 << qi
                c_used |= 1 << ci
                matched += 1
                break

    # Secondary pass: singular/possessive stem match (e.g., "Ali's" -> "alis" matches "ali")
    for qi, qt in enumerate(q_toks):
        if q_used & (1 << qi):
            continue
        for ci, ct in enumerate(c_toks):
            if c_used & (1 << ci):
                continue
            if (len(qt) >= 4 and qt.endswith("s") and qt[:-1] == ct) or (
                len(ct) >= 4 and ct.endswith("s") and ct[:-1] == qt
            ):
                q_used |= 1 << qi
                c_used |= 1 << ci
                matched += 1
                fuzzy_stem_matches += 1
                break

    score = 0
    if matched > 0 or compact_exact:
        score = (2000 * matched) // (len(q_toks) + len(c_toks)) - (fuzzy_stem_matches * 10)
        if compact_exact:
            score = max(score + 300, 1280)
        elif matched == len(q_toks) and len(q_toks) >= 2:
            score += 200
            extra = len(c_toks) - matched
            score -= min(extra * extra_penalty_step, extra_penalty_cap)
        elif len(c_compact) >= 6 and len(q_compact) >= 6 and len(q_toks) >= 2 and q_compact in c_compact:
            score += 100

        if not compact_exact:
            for qi in range(len(q_toks)):
                if not (q_used & (1 << qi)) and _is_sequel_number_token(q_toks, qi):
                    score -= 240
            for ci in range(len(c_toks)):
                if not (c_used & (1 << ci)) and _is_sequel_number_token(c_toks, ci):
                    score -= 180

    # Fallback 1: exact main-title match when catalog entry appends a subtitle ("Title - Subtitle")
    if c_has_subtitle and c_main_compact and len(q_compact) >= 4 and q_compact == c_main_compact:
        extra_sub = max(0, len(c_toks) - len(c_main_toks))
        score = max(score, 960 - min(extra_sub * 8, 64))

    # Fallback 2: exact match after stripping creator/brand possessive prefix ("Jim Henson's Muppets" -> "muppets")
    if c_unbrand_compact and len(q_compact) >= 5 and q_compact == c_unbrand_compact:
        extra_all = max(0, len(c_toks) - len(q_toks))
        score = max(score, 900 - min(extra_all * 8, 64))

    # Fallback 3: exact leading-phrase prefix match on main title ("Maui Mallard" -> "Maui Mallard in Cold Shadow",
    # "Sportsman's Pack" -> "Sportsmans Pack 2 in 1 - ...") without sequel-number mismatch
    if (
        len(q_toks) >= 2
        and len(q_compact) >= 8
        and len(c_main_toks) > len(q_toks)
        and c_main_toks[: len(q_toks)] == q_toks
        and not _has_disallowed_extra_digits(c_main_toks[len(q_toks) :])
    ):
        extra_main = len(c_main_toks) - len(q_toks)
        score = max(score, 860 - min(extra_main * 12, 60))

    # Fallback 4: compound title + single edition/build tag ("xenocrisis_gold_v1_0_0" -> "Xeno Crisis")
    if (
        len(q_toks) == 2
        and len(q_toks[0]) >= 8
        and q_toks[1] in _BUILD_EDITION_SUFFIXES
        and q_toks[0] == c_compact
    ):
        score = max(score, 900)

    return score


class _LibretroIndex:
    """Pre-tokenized Libretro Named_Boxarts index with exact inverted-index lookup."""

    def __init__(self, entries: list[str]) -> None:
        self.names: list[str] = []
        self.low_names: list[str] = []
        self.tokens: list[tuple[str, ...]] = []
        self.compacts: list[str] = []
        self.main_tokens: list[tuple[str, ...]] = []
        self.main_compacts: list[str] = []
        self.has_subtitles: list[bool] = []
        self.unbrand_compacts: list[str] = []
        self.tag_counts: list[int] = []
        self.exact_set: set[str] = set()
        self.compact_map: dict[str, list[int]] = {}
        self.main_compact_map: dict[str, list[int]] = {}
        self.unbrand_compact_map: dict[str, list[int]] = {}
        self.token_index: dict[str, list[int]] = {}

        for raw in entries:
            name = raw.strip()
            if not name:
                continue
            idx = len(self.names)
            toks, compact = _tokenize_title(name)
            main_toks, main_compact, has_sub, unbrand_compact = _extract_title_variants(name)
            self.names.append(name)
            self.low_names.append(name.lower())
            self.tokens.append(toks)
            self.compacts.append(compact)
            self.main_tokens.append(main_toks)
            self.main_compacts.append(main_compact)
            self.has_subtitles.append(has_sub)
            self.unbrand_compacts.append(unbrand_compact)
            self.tag_counts.append(name.count("(") + name.count("["))
            self.exact_set.add(name)
            if compact:
                self.compact_map.setdefault(compact, []).append(idx)
            if has_sub and main_compact:
                self.main_compact_map.setdefault(main_compact, []).append(idx)
            if unbrand_compact:
                self.unbrand_compact_map.setdefault(unbrand_compact, []).append(idx)
            for tok in set(toks):
                self.token_index.setdefault(tok, []).append(idx)

    def find_best(self, rom_stem: str) -> str | None:
        exact_sanitized = _sanitize_libretro_name(rom_stem)
        if exact_sanitized in self.exact_set:
            return exact_sanitized

        q_toks, q_compact = _tokenize_title(rom_stem)
        if not q_toks:
            return None

        cand_indices: set[int] = set()
        if q_compact:
            for mp in (self.compact_map, self.main_compact_map, self.unbrand_compact_map):
                hits = mp.get(q_compact)
                if hits:
                    cand_indices.update(hits)
        if len(q_toks) == 2 and len(q_toks[0]) >= 8 and q_toks[1] in _BUILD_EDITION_SUFFIXES:
            hits = self.compact_map.get(q_toks[0])
            if hits:
                cand_indices.update(hits)
        for tok in q_toks:
            hits = self.token_index.get(tok)
            if hits:
                cand_indices.update(hits)
            if len(tok) >= 4 and tok.endswith("s"):
                stem_hits = self.token_index.get(tok[:-1])
                if stem_hits:
                    cand_indices.update(stem_hits)
        if not cand_indices:
            return None

        q_low = rom_stem.lower()
        q_wants_beta = "beta" in q_low
        q_wants_proto = "proto" in q_low
        q_wants_demo = "demo" in q_low
        q_wants_unl = "unl" in q_low or "pirate" in q_low
        q_wants_de = any(t in q_low for t in ("(germany)", "(g)", "(de)", "(d)", "(austria)"))
        q_wants_fr = any(t in q_low for t in ("(france)", "(f)", "(fr)"))
        q_wants_es = any(t in q_low for t in ("(spain)", "(s)", "(es)"))
        q_wants_it = any(t in q_low for t in ("(italy)", "(i)", "(it)"))
        q_wants_eu = (
            q_wants_de
            or q_wants_fr
            or q_wants_es
            or q_wants_it
            or "(europe" in q_low
            or "(e)" in q_low
            or "(en,fr,de" in q_low
        )
        q_wants_jp = "(japan)" in q_low or "(j)" in q_low

        best_score = 0
        best_name: str | None = None

        for idx in sorted(cand_indices):
            score = _score_title_tokens(
                q_toks,
                q_compact,
                self.tokens[idx],
                self.compacts[idx],
                20,
                120,
                c_main_toks=self.main_tokens[idx],
                c_main_compact=self.main_compacts[idx],
                c_has_subtitle=self.has_subtitles[idx],
                c_unbrand_compact=self.unbrand_compacts[idx],
            )
            if score < 760:
                continue

            low = self.low_names[idx]
            if q_wants_de and "(germany)" in low:
                score += 38
            elif q_wants_fr and "(france)" in low:
                score += 38
            elif q_wants_es and "(spain)" in low:
                score += 38
            elif q_wants_it and "(italy)" in low:
                score += 38
            elif q_wants_eu and "(europe" in low:
                score += 34
            elif q_wants_jp and "(japan)" in low:
                score += 34
            elif "(usa)" in low:
                score += 30
            elif "(usa, europe)" in low:
                score += 28
            elif "(usa," in low:
                score += 26
            elif "(world)" in low:
                score += 24
            elif "(japan, usa)" in low:
                score += 18
            elif "(europe" in low:
                score += 16
            elif "(japan)" in low:
                score += 8

            tag_count = self.tag_counts[idx]
            if tag_count > 1:
                score -= min((tag_count - 1) * 8, 32)

            if not q_wants_beta and "(beta" in low:
                score -= 60
            if not q_wants_proto and "(proto" in low:
                score -= 60
            if not q_wants_demo and ("(demo" in low or "(kiosk)" in low or "(sample" in low):
                score -= 60
            if not q_wants_unl and ("(unl)" in low or "(pirate)" in low or "hack" in low):
                score -= 60
            if "(alternate)" in low:
                score -= 30
            if "(virtual console" in low:
                score -= 25
            if "switch online)" in low:
                score -= 25
            if "mini)" in low:
                score -= 25
            if "collection)" in low:
                score -= 25

            if score > best_score:
                best_score = score
                best_name = self.names[idx]

        return best_name if best_score >= 760 else None


class _LaunchBoxIndex:
    """Pre-tokenized LaunchBox TSV index (<Title>\\t<PrimaryFile>[|<FallbackPng>])."""

    def __init__(self, lines: list[str]) -> None:
        self.titles: list[str] = []
        self.primaries: list[str] = []
        self.fallbacks: list[str] = []
        self.tokens: list[tuple[str, ...]] = []
        self.compacts: list[str] = []
        self.main_tokens: list[tuple[str, ...]] = []
        self.main_compacts: list[str] = []
        self.has_subtitles: list[bool] = []
        self.unbrand_compacts: list[str] = []
        self.compact_map: dict[str, list[int]] = {}
        self.main_compact_map: dict[str, list[int]] = {}
        self.unbrand_compact_map: dict[str, list[int]] = {}
        self.token_index: dict[str, list[int]] = {}

        for raw in lines:
            line = raw.rstrip("\r\n")
            if "\t" not in line:
                continue
            title, media = line.split("\t", 1)
            if not title or not media:
                continue
            if "|" in media:
                primary, fallback = media.split("|", 1)
            else:
                primary, fallback = media, ""
            if not primary:
                continue
            toks, compact = _tokenize_title(title)
            if not toks:
                continue
            main_toks, main_compact, has_sub, unbrand_compact = _extract_title_variants(title)
            idx = len(self.titles)
            self.titles.append(title)
            self.primaries.append(primary)
            self.fallbacks.append(fallback)
            self.tokens.append(toks)
            self.compacts.append(compact)
            self.main_tokens.append(main_toks)
            self.main_compacts.append(main_compact)
            self.has_subtitles.append(has_sub)
            self.unbrand_compacts.append(unbrand_compact)
            if compact:
                self.compact_map.setdefault(compact, []).append(idx)
            if has_sub and main_compact:
                self.main_compact_map.setdefault(main_compact, []).append(idx)
            if unbrand_compact:
                self.unbrand_compact_map.setdefault(unbrand_compact, []).append(idx)
            for tok in set(toks):
                self.token_index.setdefault(tok, []).append(idx)

    def find_best(self, rom_stem: str) -> tuple[str, str, str] | None:
        q_toks, q_compact = _tokenize_title(rom_stem)
        if not q_toks:
            return None

        cand_indices: set[int] = set()
        if q_compact:
            for mp in (self.compact_map, self.main_compact_map, self.unbrand_compact_map):
                hits = mp.get(q_compact)
                if hits:
                    cand_indices.update(hits)
        if len(q_toks) == 2 and len(q_toks[0]) >= 8 and q_toks[1] in _BUILD_EDITION_SUFFIXES:
            hits = self.compact_map.get(q_toks[0])
            if hits:
                cand_indices.update(hits)
        for tok in q_toks:
            hits = self.token_index.get(tok)
            if hits:
                cand_indices.update(hits)
            if len(tok) >= 4 and tok.endswith("s"):
                stem_hits = self.token_index.get(tok[:-1])
                if stem_hits:
                    cand_indices.update(stem_hits)
        if not cand_indices:
            return None

        best_score = 0
        best_idx = -1
        for idx in sorted(cand_indices):
            score = _score_title_tokens(
                q_toks,
                q_compact,
                self.tokens[idx],
                self.compacts[idx],
                25,
                150,
                c_main_toks=self.main_tokens[idx],
                c_main_compact=self.main_compacts[idx],
                c_has_subtitle=self.has_subtitles[idx],
                c_unbrand_compact=self.unbrand_compacts[idx],
            )
            if score < 760:
                continue
            if self.primaries[idx].lower().endswith(".png"):
                score += 4
            if score > best_score:
                best_score = score
                best_idx = idx

        if best_idx < 0 or best_score < 760:
            return None
        return self.primaries[best_idx], self.fallbacks[best_idx], self.titles[best_idx]


class _KeepAliveFetcher:
    """Thread-local HTTP/1.1 keep-alive connection pool for fast concurrent image & index fetches."""

    def __init__(self, timeout: float = 15.0) -> None:
        self._timeout = timeout
        self._local = threading.local()
        self._ssl_ctx = ssl.create_default_context()
        self._lock = threading.Lock()
        self._all_conns: list[http.client.HTTPConnection] = []

    def _get_pool(self) -> dict[tuple[str, str, int], http.client.HTTPConnection]:
        pool = getattr(self._local, "pool", None)
        if pool is None:
            pool = {}
            self._local.pool = pool
        return pool

    def _get_conn(self, scheme: str, host: str, port: int) -> http.client.HTTPConnection:
        pool = self._get_pool()
        key = (scheme, host, port)
        conn = pool.get(key)
        if conn is None:
            if scheme == "https":
                conn = http.client.HTTPSConnection(host, port, timeout=self._timeout, context=self._ssl_ctx)
            else:
                conn = http.client.HTTPConnection(host, port, timeout=self._timeout)
            pool[key] = conn
            with self._lock:
                self._all_conns.append(conn)
        return conn

    def _drop_conn(self, scheme: str, host: str, port: int) -> None:
        pool = self._get_pool()
        conn = pool.pop((scheme, host, port), None)
        if conn is not None:
            try:
                conn.close()
            except OSError:
                pass

    def close_all(self) -> None:
        with self._lock:
            conns = list(self._all_conns)
            self._all_conns.clear()
        for conn in conns:
            try:
                conn.close()
            except OSError:
                pass

    def fetch(
        self,
        url: str,
        headers: dict[str, str] | None = None,
        max_bytes: int = MAX_ART_DOWNLOAD_BYTES,
        cancel_event: threading.Event | None = None,
    ) -> tuple[int, bytes, str]:
        cur_url = url
        req_headers = {"User-Agent": USER_AGENT, "Connection": "keep-alive"}
        if headers:
            req_headers.update(headers)

        for _redirect in range(5):
            if cancel_event and cancel_event.is_set():
                raise RuntimeError("Cancelled")
            _validate_http_url(cur_url)
            parsed = urllib.parse.urlparse(cur_url)
            scheme = parsed.scheme.lower()
            host = parsed.hostname or ""
            port = parsed.port or (443 if scheme == "https" else 80)
            path = parsed.path or "/"
            if parsed.query:
                path = f"{path}?{parsed.query}"

            last_exc: Exception | None = None
            for attempt in range(2):
                conn = self._get_conn(scheme, host, port)
                try:
                    conn.request("GET", path, headers=req_headers)
                    resp = conn.getresponse()
                    status = resp.status
                    location = resp.getheader("Location")
                    encoding = (resp.getheader("Content-Encoding") or "").lower()

                    if status in (301, 302, 303, 307, 308) and location:
                        resp.read()
                        cur_url = urllib.parse.urljoin(cur_url, location)
                        last_exc = None
                        break

                    chunks: list[bytes] = []
                    total = 0
                    while True:
                        if cancel_event and cancel_event.is_set():
                            self._drop_conn(scheme, host, port)
                            raise RuntimeError("Cancelled")
                        chunk = resp.read(65536)
                        if not chunk:
                            break
                        total += len(chunk)
                        if total > max_bytes:
                            self._drop_conn(scheme, host, port)
                            raise RuntimeError(f"Response exceeded {max_bytes} byte limit")
                        chunks.append(chunk)

                    body = b"".join(chunks)
                    if status == 200 and encoding == "gzip" and body[:2] == b"\x1f\x8b":
                        body = gzip.decompress(body)
                    return status, body, cur_url
                except (
                    http.client.RemoteDisconnected,
                    http.client.BadStatusLine,
                    http.client.CannotSendRequest,
                    http.client.ResponseNotReady,
                    ConnectionResetError,
                    BrokenPipeError,
                    OSError,
                ) as exc:
                    self._drop_conn(scheme, host, port)
                    last_exc = exc
                    if attempt == 0 and not (cancel_event and cancel_event.is_set()):
                        continue
                    raise
            else:
                if last_exc is not None:
                    raise last_exc
        raise RuntimeError("Too many redirects")

    def download_image(
        self,
        url: str,
        cancel_event: threading.Event | None = None,
    ) -> tuple[str, bytes]:
        """Downloads an image, following Libretro GitHub text-symlink redirects (up to 2 hops)."""
        cur_url = url
        for hop in range(3):
            try:
                status, body, final_url = self.fetch(cur_url, max_bytes=MAX_ART_DOWNLOAD_BYTES, cancel_event=cancel_event)
            except RuntimeError as exc:
                if str(exc) == "Cancelled":
                    return "cancelled", b""
                return "error", b""
            except OSError:
                return "error", b""

            if status in (404, 410):
                return "not_found", b""
            if status != 200:
                return "error", b""

            is_img = (
                len(body) > 64
                and (
                    body.startswith(_PNG_MAGIC)
                    or body.startswith(_JPEG_MAGIC)
                    or (len(body) >= 12 and body[:4] == b"RIFF" and body[8:12] == b"WEBP")
                )
            )
            if is_img:
                return "ok", body

            # Follow libretro-thumbnails Git symlinks (plain-text filename pointing to canonical .png)
            if hop < 2 and 4 < len(body) <= 255:
                try:
                    target = body.decode("utf-8").strip()
                except UnicodeDecodeError:
                    target = ""
                if target.startswith("./"):
                    target = target[2:]
                if (
                    target.lower().endswith(".png")
                    and "/" not in target
                    and "\\" not in target
                    and all(ord(c) >= 0x20 for c in target)
                ):
                    slash = final_url.rfind("/")
                    if slash != -1:
                        next_url = final_url[: slash + 1] + _libretro_url_encode(target)
                        if next_url != cur_url:
                            cur_url = next_url
                            continue
            return "not_found", b""
        return "not_found", b""


class BoxArtScraperEngine:
    """High-speed desktop GemOS box art scraper (Libretro Thumbnails + LaunchBox fallback -> GBAR RAW)."""

    def __init__(
        self,
        art_root: Path,
        refresh_indexes: bool = False,
        fetcher: _KeepAliveFetcher | None = None,
    ) -> None:
        self.art_root = art_root
        self.refresh_indexes = refresh_indexes
        self.fetcher = fetcher or _KeepAliveFetcher()
        self._idx_lock = threading.Lock()
        self._sys_locks: dict[str, threading.Lock] = {}
        self._libretro_indexes: dict[str, _LibretroIndex | None] = {}
        self._launchbox_indexes: dict[str, _LaunchBoxIndex | None] = {}

    def _get_sys_lock(self, key: str) -> threading.Lock:
        with self._idx_lock:
            lock = self._sys_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._sys_locks[key] = lock
            return lock

    def libretro_index_path(self, system: BoxArtSystem) -> Path:
        return self.art_root / system.key / ".index_v2.txt"

    def launchbox_index_path(self, system: BoxArtSystem) -> Path:
        return self.art_root / system.key / ".lb_index_v1.tsv"

    def ensure_libretro_index(
        self,
        system: BoxArtSystem,
        log_fn: Callable[[str], None] = print,
        cancel_event: threading.Event | None = None,
    ) -> _LibretroIndex | None:
        with self._get_sys_lock(f"lr:{system.key}"):
            if system.key in self._libretro_indexes:
                return self._libretro_indexes[system.key]

            idx_path = self.libretro_index_path(system)
            if not self.refresh_indexes and idx_path.is_file() and idx_path.stat().st_size > 64:
                try:
                    lines = idx_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    index = _LibretroIndex(lines)
                    self._libretro_indexes[system.key] = index
                    log_fn(f"[IDX] Loaded cached Libretro {system.label} index ({len(index.names):,} titles).")
                    return index
                except OSError:
                    pass

            api_url = f"{LIBRETRO_API_BASE}{system.libretro_repo}/git/trees/master:Named_Boxarts"
            log_fn(f"[IDX] Fetching Libretro {system.label} box art index...")
            last_err: str | None = None
            try:
                status, body, _ = self.fetcher.fetch(
                    api_url,
                    headers={"Accept": "application/vnd.github+json", "Accept-Encoding": "gzip"},
                    max_bytes=32 * 1024 * 1024,
                    cancel_event=cancel_event,
                )
                if status == 200:
                    doc = json.loads(body.decode("utf-8", errors="replace"))
                    tree = doc.get("tree", []) if isinstance(doc, dict) else []
                    names: list[str] = []
                    for item in tree:
                        if not isinstance(item, dict):
                            continue
                        p = item.get("path", "")
                        if not isinstance(p, str) or not p.endswith(".png"):
                            continue
                        if p.startswith("Named_Boxarts/"):
                            p = p[len("Named_Boxarts/") :]
                        stem = p[:-4]
                        if stem and "/" not in stem and "\n" not in stem:
                            names.append(stem)
                    if names:
                        idx_path.parent.mkdir(parents=True, exist_ok=True)
                        tmp = idx_path.with_name(f".tmp_{idx_path.name}")
                        tmp.write_text("\n".join(names) + "\n", encoding="utf-8")
                        os.replace(tmp, idx_path)
                        index = _LibretroIndex(names)
                        self._libretro_indexes[system.key] = index
                        log_fn(f"[IDX] Cached Libretro {system.label} index ({len(index.names):,} titles).")
                        return index
                last_err = f"HTTP {status}"
            except Exception as exc:
                if str(exc) == "Cancelled":
                    return None
                last_err = str(exc)

            # Fallback to GemOS v1.2.6 rate-limit-free prebuilt gzipped indexes (Fastly + jsDelivr)
            mirror_urls = (
                f"https://raw.githubusercontent.com/{LAUNCHBOX_INDEX_REPO}/main/data/libretro_index/{system.key}.txt.gz",
                f"https://cdn.jsdelivr.net/gh/{LAUNCHBOX_INDEX_REPO}@main/data/libretro_index/{system.key}.txt.gz",
            )
            for mirror_url in mirror_urls:
                if cancel_event and cancel_event.is_set():
                    return None
                try:
                    status, body, _ = self.fetcher.fetch(
                        mirror_url,
                        max_bytes=16 * 1024 * 1024,
                        cancel_event=cancel_event,
                    )
                    if status == 200 and len(body) > 16:
                        plain_bytes = gzip.decompress(body) if body[:2] == b"\x1f\x8b" else body
                        plain_text = plain_bytes.decode("utf-8", errors="replace")
                        names = [
                            ln for ln in plain_text.splitlines()
                            if ln and "/" not in ln
                        ]
                        if names:
                            idx_path.parent.mkdir(parents=True, exist_ok=True)
                            tmp = idx_path.with_name(f".tmp_{idx_path.name}")
                            tmp.write_text("\n".join(names) + "\n", encoding="utf-8")
                            os.replace(tmp, idx_path)
                            index = _LibretroIndex(names)
                            self._libretro_indexes[system.key] = index
                            log_fn(
                                f"[IDX] Cached Libretro {system.label} index via GemOS mirror ({len(index.names):,} titles)."
                            )
                            return index
                except Exception as exc:
                    if str(exc) == "Cancelled":
                        return None
                    last_err = str(exc)

            log_fn(
                f"[!] Libretro {system.label} index unavailable ({last_err or 'fetch failed'}); using direct URL fallback."
            )
            self._libretro_indexes[system.key] = None
            return None

    def ensure_launchbox_index(
        self,
        system: BoxArtSystem,
        log_fn: Callable[[str], None] = print,
        cancel_event: threading.Event | None = None,
    ) -> _LaunchBoxIndex | None:
        with self._get_sys_lock(f"lb:{system.key}"):
            if system.key in self._launchbox_indexes:
                return self._launchbox_indexes[system.key]

            idx_path = self.launchbox_index_path(system)
            if not self.refresh_indexes and idx_path.is_file() and idx_path.stat().st_size > 64:
                try:
                    lines = idx_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    index = _LaunchBoxIndex(lines)
                    self._launchbox_indexes[system.key] = index
                    log_fn(f"[IDX] Loaded cached LaunchBox {system.label} index ({len(index.titles):,} entries).")
                    return index
                except OSError:
                    pass

            mirror_urls = (
                f"https://raw.githubusercontent.com/{LAUNCHBOX_INDEX_REPO}/main/data/launchbox_index/{system.key}.tsv.gz",
                f"https://cdn.jsdelivr.net/gh/{LAUNCHBOX_INDEX_REPO}@main/data/launchbox_index/{system.key}.tsv.gz",
                f"https://raw.githubusercontent.com/{LAUNCHBOX_INDEX_REPO}/beta/data/launchbox_index/{system.key}.tsv.gz",
            )
            log_fn(f"[IDX] Fetching LaunchBox {system.label} fallback index...")
            last_err: str | None = None
            for url in mirror_urls:
                if cancel_event and cancel_event.is_set():
                    return None
                try:
                    status, body, _ = self.fetcher.fetch(
                        url,
                        max_bytes=8 * 1024 * 1024,
                        cancel_event=cancel_event,
                    )
                    if status == 200 and len(body) > 32:
                        plain_bytes = gzip.decompress(body) if body[:2] == b"\x1f\x8b" else body
                        plain_text = plain_bytes.decode("utf-8", errors="replace")
                        idx_path.parent.mkdir(parents=True, exist_ok=True)
                        tmp = idx_path.with_name(f".tmp_{idx_path.name}")
                        tmp.write_text(plain_text, encoding="utf-8")
                        os.replace(tmp, idx_path)
                        index = _LaunchBoxIndex(plain_text.splitlines())
                        self._launchbox_indexes[system.key] = index
                        log_fn(f"[IDX] Cached LaunchBox {system.label} index ({len(index.titles):,} entries).")
                        return index
                    last_err = f"HTTP {status}"
                except Exception as exc:
                    if str(exc) == "Cancelled":
                        return None
                    last_err = str(exc)

            if last_err and last_err != "HTTP 404":
                log_fn(f"[!] LaunchBox {system.label} index fetch failed ({last_err}).")
            self._launchbox_indexes[system.key] = None
            return None

    def _try_libretro_download(
        self,
        system: BoxArtSystem,
        folder: str,
        name: str,
        cancel_event: threading.Event | None,
    ) -> tuple[str, bytes]:
        enc = _libretro_url_encode(name)
        url = f"{LIBRETRO_RAW_BASE}{system.libretro_repo}/master/{folder}/{enc}.png"
        status, img_bytes = self.fetcher.download_image(url, cancel_event=cancel_event)
        if status == "error" and not (cancel_event and cancel_event.is_set()):
            mirror_url = f"{LIBRETRO_CDN_BASE}{system.libretro_repo}@master/{folder}/{enc}.png"
            status, img_bytes = self.fetcher.download_image(mirror_url, cancel_event=cancel_event)
        return status, img_bytes

    def scrape_job(
        self,
        job: RomArtJob,
        overwrite: bool = False,
        log_fn: Callable[[str], None] = print,
        cancel_event: threading.Event | None = None,
    ) -> tuple[str, str]:
        """Scrapes and converts a single ROM's box art into GemOS GBAR .raw format."""
        if cancel_event and cancel_event.is_set():
            return "cancelled", ""
        if not overwrite and job.art_path.is_file():
            try:
                if job.art_path.stat().st_size >= 8:
                    return "skipped", "already cached"
            except OSError:
                pass

        exact = _sanitize_libretro_name(job.rom_stem)
        base = _sanitize_libretro_name(_strip_rom_tags(job.rom_stem))
        shifted = _sanitize_libretro_name(_shift_leading_article(_strip_rom_tags(job.rom_stem)))

        lr_error = False
        lb_error = False
        lr_index = self.ensure_libretro_index(job.system, log_fn=log_fn, cancel_event=cancel_event)
        if cancel_event and cancel_event.is_set():
            return "cancelled", ""

        # Source 1: Libretro Thumbnails (exact/fuzzy offline match -> 1 HTTPS GET)
        lr_candidates: list[tuple[str, str]] = []
        if lr_index is not None:
            match_name = lr_index.find_best(job.rom_stem)
            if match_name:
                lr_candidates.append(("Named_Boxarts", match_name))
            elif exact:
                lr_candidates.append(("Named_Titles", exact))
        else:
            seen_c: set[str] = set()
            for cand in (
                exact,
                f"{base} (USA)" if base else "",
                f"{base} (USA, Europe)" if base else "",
                f"{base} (World)" if base else "",
                f"{base} (Europe)" if base else "",
                f"{base} (Europe) (En,Fr,De,Es,It)" if base else "",
                f"{base} (Europe) (En,Fr,De)" if base else "",
                f"{base} (Germany)" if base else "",
                f"{base} (Japan)" if base else "",
                f"{shifted} (USA)" if shifted else "",
                f"{shifted} (USA, Europe)" if shifted else "",
                f"{shifted} (Europe)" if shifted else "",
            ):
                if cand and cand not in seen_c:
                    seen_c.add(cand)
                    lr_candidates.append(("Named_Boxarts", cand))
            if exact:
                lr_candidates.append(("Named_Titles", exact))

        for folder, cand_name in lr_candidates:
            if cancel_event and cancel_event.is_set():
                return "cancelled", ""
            status, img_bytes = self._try_libretro_download(job.system, folder, cand_name, cancel_event)
            if status == "cancelled":
                return "cancelled", ""
            if status == "error":
                lr_error = True
                break
            if status == "ok":
                try:
                    gbar_bytes, w, h = encode_image_to_gbar_bytes(img_bytes)
                    save_gbar_atomic(gbar_bytes, job.art_path)
                    return "found_libretro", f"{w}x{h} ({cand_name})"
                except Exception:
                    # Fall through to LaunchBox if image failed to decode
                    break

        # Source 2: LaunchBox Games DB fallback (ROM hacks, homebrews, ModRetro, GB<->GBC cross-check).
        # Runs even if Libretro/GitHub had a transport error so a hiccup on one host never blocks the other.
        if not (cancel_event and cancel_event.is_set()):
            lb_systems = [job.system]
            if job.system.key == "gb":
                lb_systems.append(BOXART_SYSTEM_BY_KEY["gbc"])
            elif job.system.key == "gbc":
                lb_systems.append(BOXART_SYSTEM_BY_KEY["gb"])

            for lb_sys in lb_systems:
                if cancel_event and cancel_event.is_set():
                    return "cancelled", ""
                lb_index = self.ensure_launchbox_index(lb_sys, log_fn=log_fn, cancel_event=cancel_event)
                if lb_index is None:
                    continue
                hit = lb_index.find_best(job.rom_stem)
                if not hit:
                    continue
                primary_file, fallback_png, matched_title = hit
                rel_files = [primary_file] if primary_file else []
                if fallback_png and fallback_png != primary_file:
                    rel_files.append(fallback_png)
                for rel_file in rel_files:
                    status, img_bytes = self.fetcher.download_image(
                        f"{LAUNCHBOX_IMAGE_CDN}{rel_file}",
                        cancel_event=cancel_event,
                    )
                    if status == "cancelled":
                        return "cancelled", ""
                    if status == "error":
                        lb_error = True
                        break
                    if status == "ok":
                        try:
                            gbar_bytes, w, h = encode_image_to_gbar_bytes(img_bytes)
                            save_gbar_atomic(gbar_bytes, job.art_path)
                            return "found_launchbox", f"{w}x{h} (LaunchBox: {matched_title})"
                        except Exception:
                            continue
                break

        if lr_error or lb_error:
            return "error", "network error"
        return "not_found", "no match"

    def scrape_batch(
        self,
        jobs: list[RomArtJob],
        overwrite: bool = False,
        max_workers: int = 8,
        cancel_event: threading.Event | None = None,
        log_fn: Callable[[str], None] = print,
        progress_fn: Callable[[ScrapeStats, RomArtJob | None, str, str], None] | None = None,
    ) -> ScrapeStats:
        """Runs concurrent box art scraping across all jobs and returns final ScrapeStats."""
        if not has_pillow():
            raise RuntimeError("Pillow is required for box art scraping. Install it with: pip install pillow")

        t0 = time.monotonic()
        stats = ScrapeStats(total=len(jobs))
        pending: list[RomArtJob] = []

        for job in jobs:
            if not overwrite and job.already_cached:
                stats.processed += 1
                stats.skipped_cached += 1
            else:
                pending.append(job)

        if progress_fn is not None:
            progress_fn(stats.snapshot(), None, "init", "")

        if not pending:
            stats.elapsed_sec = time.monotonic() - t0
            return stats

        workers = max(1, min(16, max_workers))
        needed_systems: list[BoxArtSystem] = []
        seen_sys: set[str] = set()
        for job in pending:
            if job.system.key not in seen_sys:
                seen_sys.add(job.system.key)
                needed_systems.append(job.system)

        try:
            # Pre-warm Libretro indexes in parallel (max 4 concurrent GitHub API fetches)
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, len(needed_systems))) as idx_pool:
                idx_futs = [
                    idx_pool.submit(self.ensure_libretro_index, s, log_fn, cancel_event)
                    for s in needed_systems
                ]
                for fut in concurrent.futures.as_completed(idx_futs):
                    fut.result()

            if cancel_event and cancel_event.is_set():
                stats.cancelled = True
                stats.elapsed_sec = time.monotonic() - t0
                return stats

            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                fut_to_job = {
                    pool.submit(self.scrape_job, job, overwrite, log_fn, cancel_event): job
                    for job in pending
                }
                for fut in concurrent.futures.as_completed(fut_to_job):
                    job = fut_to_job[fut]
                    try:
                        outcome, detail = fut.result()
                    except Exception as exc:
                        outcome, detail = "error", str(exc)

                    if outcome == "cancelled":
                        stats.cancelled = True
                    else:
                        stats.processed += 1
                        if outcome == "found_libretro":
                            stats.found_libretro += 1
                        elif outcome == "found_launchbox":
                            stats.found_launchbox += 1
                        elif outcome == "skipped":
                            stats.skipped_cached += 1
                        elif outcome == "not_found":
                            stats.not_found += 1
                            stats.missing_items.append((job.system.label, job.rom_stem))
                        else:
                            stats.errors += 1
                            stats.error_items.append((job.system.label, job.rom_stem, detail or "unknown error"))

                    if progress_fn is not None:
                        stats.elapsed_sec = time.monotonic() - t0
                        progress_fn(stats.snapshot(), job, outcome, detail)
        finally:
            self.fetcher.close_all()

        if cancel_event and cancel_event.is_set():
            stats.cancelled = True
        stats.missing_items.sort(key=lambda item: (item[0].casefold(), item[1].casefold()))
        stats.error_items.sort(key=lambda item: (item[0].casefold(), item[1].casefold()))
        stats.elapsed_sec = time.monotonic() - t0
        return stats


_SYSTEM_ALIASES: dict[str, str] = {
    "gb": "gb",
    "gameboy": "gb",
    "gbc": "gbc",
    "gameboycolor": "gbc",
    "gba": "gba",
    "gameboyadvance": "gba",
    "nes": "nes",
    "fc": "nes",
    "famicom": "nes",
    "snes": "snes",
    "sfc": "snes",
    "superfamicom": "snes",
    "n64": "n64",
    "md": "md",
    "megadrive": "md",
    "genesis": "md",
    "gen": "md",
}


def parse_boxart_systems_arg(spec: str | None) -> set[str] | None:
    """Parses a comma-separated --systems string into canonical BoxArtSystem keys."""
    if spec is None or not spec.strip():
        return None
    result: set[str] = set()
    unknown: list[str] = []
    for raw in spec.split(","):
        tok = re.sub(r"[\s_-]+", "", raw.strip().lower())
        if not tok:
            continue
        if tok == "all":
            return set(BOXART_SYSTEM_BY_KEY.keys())
        canon = _SYSTEM_ALIASES.get(tok)
        if canon is None:
            unknown.append(raw.strip())
        else:
            result.add(canon)
    if unknown:
        valid = ", ".join(s.key for s in BOXART_SYSTEMS)
        raise ValueError(f"Unknown system(s): {', '.join(unknown)}. Supported: {valid}")
    return result or None


def run_cli_boxart_scrape(
    targets: list[Path],
    art_root: Path,
    allowed_systems: set[str] | None = None,
    overwrite: bool = False,
    refresh_indexes: bool = False,
    workers: int = 8,
    recursive: bool = True,
    log_fn: Callable[[str], None] = print,
) -> int:
    """Headless CLI entrypoint for scraping GemOS GBAR box art."""
    if not has_pillow():
        log_fn("[ERR] Pillow is required for box art scraping. Install it with: pip install pillow")
        return 1

    missing = [str(p) for p in targets if not p.exists()]
    if missing:
        log_fn(f"[ERR] Target path(s) not found: {', '.join(missing)}")
        return 1

    log_fn(f"Scanning for supported ROMs ({', '.join(str(p) for p in targets)})...")
    jobs = scan_roms_for_boxart(
        targets,
        art_root=art_root,
        allowed_systems=allowed_systems,
        recursive=recursive,
    )
    if not jobs:
        log_fn("No supported ROM files found.")
        return 0

    by_sys: dict[str, int] = {}
    cached_cnt = 0
    for j in jobs:
        by_sys[j.system.label] = by_sys.get(j.system.label, 0) + 1
        if j.already_cached:
            cached_cnt += 1
    breakdown = ", ".join(f"{k}: {v}" for k, v in sorted(by_sys.items()))
    to_scrape = len(jobs) if overwrite else (len(jobs) - cached_cnt)
    log_fn(
        f"Found {len(jobs)} ROM(s) [{breakdown}] — {cached_cnt} cached, {to_scrape} to scrape -> {art_root}"
    )

    engine = BoxArtScraperEngine(art_root=art_root, refresh_indexes=refresh_indexes)

    def _on_progress(_stats: ScrapeStats, job: RomArtJob | None, outcome: str, detail: str) -> None:
        if job is None:
            return
        if outcome == "found_libretro":
            log_fn(f"[OK] [{job.system.label}] {job.rom_stem} -> {detail}")
        elif outcome == "found_launchbox":
            log_fn(f"[LB] [{job.system.label}] {job.rom_stem} -> {detail}")
        elif outcome == "not_found":
            log_fn(f"[--] [{job.system.label}] {job.rom_stem} (no match)")
        elif outcome == "error":
            log_fn(f"[ERR] [{job.system.label}] {job.rom_stem}: {detail}")

    stats = engine.scrape_batch(
        jobs,
        overwrite=overwrite,
        max_workers=workers,
        log_fn=log_fn,
        progress_fn=_on_progress,
    )
    log_fn(
        f"Done in {stats.elapsed_sec:.1f}s — Found: {stats.found_total} "
        f"(Libretro: {stats.found_libretro}, LaunchBox: {stats.found_launchbox}), "
        f"Cached: {stats.skipped_cached}, Not Found: {stats.not_found}, Errors: {stats.errors}"
    )
    for line in format_scrape_recap(stats):
        log_fn(line)
    return 1 if stats.errors > 0 and stats.found_total == 0 else 0


# ---------------------------------------------------------------------------
# GemOS Cheat Cache Engine (exact /cheats/<sys>/<rom>.cht + No-Intro CRC32)
# ---------------------------------------------------------------------------

MAX_CHEAT_CANDIDATES = 24
MAX_CHEATS_PER_FILE = 512
LIBRETRO_DB_RAW_BASE = "https://raw.githubusercontent.com/libretro/libretro-database/master/"
LIBRETRO_DB_API_BASE = "https://api.github.com/repos/libretro/libretro-database/git/trees/master:cht/"

_CHEAT_DEVICE_SUFFIXES = (
    "(Game Genie)",
    "(Code Breaker)",
    "(GameShark)",
    "(Action Replay)",
    "(Pro Action Replay)",
    "(Xploder)",
    "(diff)",
)
_CHEAT_DEVICE_TAGS = {
    "game genie",
    "code breaker",
    "gameshark",
    "action replay",
    "pro action replay",
    "xploder",
    "diff",
    "miyoo mini plus",
}
_HW_ENHANCE_TAGS = {
    "sgb enhanced",
    "gbc,sgb enhanced",
    "cgb+sgb enhanced",
    "gb compatible",
    "rumble version",
}
_CHEAT_REGION_WORDS = {
    "usa", "europe", "japan", "world", "australia", "germany", "france",
    "spain", "italy", "uk", "canada", "korea", "brazil", "netherlands",
    "sweden", "asia", "china", "taiwan", "u", "e", "j", "w", "ue", "uj",
}
_REV_TAG_RE = re.compile(r"^(?:rev\s+[0-9a-e]|v1(?:\.\d|\d))$", re.IGNORECASE)


@dataclass(frozen=True)
class CheatSystem:
    key: str
    label: str
    libretro_dir: str
    extensions: tuple[str, ...]


CHEAT_SYSTEMS: tuple[CheatSystem, ...] = (
    CheatSystem("gb", "GB", "Nintendo - Game Boy", (".gb",)),
    CheatSystem("gbc", "GBC", "Nintendo - Game Boy Color", (".gbc",)),
    CheatSystem("gba", "GBA", "Nintendo - Game Boy Advance", (".gba",)),
    CheatSystem("nes", "NES", "Nintendo - Nintendo Entertainment System", (".nes",)),
    CheatSystem("snes", "SNES", "Nintendo - Super Nintendo Entertainment System", (".sfc", ".smc")),
    CheatSystem("md", "MegaDrive", "Sega - Mega Drive - Genesis", (".md", ".gen")),
)
CHEAT_SYSTEM_BY_KEY: dict[str, CheatSystem] = {s.key: s for s in CHEAT_SYSTEMS}
_EXT_TO_CHEAT_SYSTEM: dict[str, CheatSystem] = {
    ext: sys_info for sys_info in CHEAT_SYSTEMS for ext in sys_info.extensions
}


@dataclass(frozen=True)
class CheatRomJob:
    system: CheatSystem
    rom_path: Path
    rom_stem: str
    cheat_path: Path
    already_cached: bool


@dataclass(frozen=True)
class CheatCandidate:
    name: str
    score: int


@dataclass
class CheatSearchResult:
    ok: bool = False
    crc_matched: bool = False
    exact_match: bool = False
    crc32_hex: str = ""
    catalog_sys: CheatSystem | None = None
    identified_name: str = ""
    error_msg: str = ""
    candidates: list[CheatCandidate] = field(default_factory=list)


@dataclass(frozen=True)
class AmbiguousCheatItem:
    job: CheatRomJob
    search_result: CheatSearchResult


@dataclass
class CheatBatchStats:
    total: int = 0
    processed: int = 0
    downloaded: int = 0
    crc_matched: int = 0
    skipped_cached: int = 0
    ambiguous: int = 0
    not_found: int = 0
    errors: int = 0
    cancelled: bool = False
    elapsed_sec: float = 0.0
    ambiguous_items: list[AmbiguousCheatItem] = field(default_factory=list)
    missing_items: list[tuple[str, str, str]] = field(default_factory=list)
    missing_jobs: list[tuple[CheatRomJob, str]] = field(default_factory=list)
    error_items: list[tuple[str, str, str]] = field(default_factory=list)

    def snapshot(self) -> CheatBatchStats:
        """Returns a lightweight copy of counters for thread-safe UI progress updates."""
        return CheatBatchStats(
            total=self.total,
            processed=self.processed,
            downloaded=self.downloaded,
            crc_matched=self.crc_matched,
            skipped_cached=self.skipped_cached,
            ambiguous=self.ambiguous,
            not_found=self.not_found,
            errors=self.errors,
            cancelled=self.cancelled,
            elapsed_sec=self.elapsed_sec,
        )


def detect_cheat_system(rom_path: Path) -> CheatSystem | None:
    """Detects the GemOS cheat-capable system for a ROM file (matching CheatEngine::infer_system)."""
    ext = rom_path.suffix.lower()
    if not ext:
        return None
    direct = _EXT_TO_CHEAT_SYSTEM.get(ext)
    if direct is not None:
        return direct
    if ext == ".bin" and has_megadrive_bin_header(rom_path):
        return CHEAT_SYSTEM_BY_KEY["md"]
    return None


def canonical_cheat_path(cheats_root: Path, system: CheatSystem, rom_stem: str) -> Path:
    """Returns <cheats_root>/<sys_key>/<rom_stem>.cht (exact GemOS CheatEngine::canonical_cheat_path)."""
    return cheats_root / system.key / f"{rom_stem}.cht"


def sidecar_cheat_path(rom_path: Path) -> Path:
    """Returns <rom_dir>/<rom_stem>.cht (sidecar fallback recognized by GemOS)."""
    return rom_path.with_suffix(".cht")


def has_existing_cheat_file(cheats_root: Path, system: CheatSystem, rom_path: Path, rom_stem: str) -> bool:
    """Checks both canonical /cheats/<sys>/<stem>.cht and sidecar <rom_dir>/<stem>.cht."""
    for p in (canonical_cheat_path(cheats_root, system, rom_stem), sidecar_cheat_path(rom_path)):
        try:
            if p.is_file() and p.stat().st_size > 12:
                return True
        except OSError:
            pass
    return False


def scan_roms_for_cheats(
    targets: list[Path],
    cheats_root: Path,
    allowed_systems: set[str] | None = None,
    recursive: bool = True,
) -> list[CheatRomJob]:
    """Scans folders/files for GemOS cheat-capable ROMs and returns deduplicated CheatRomJob entries."""
    jobs: list[CheatRomJob] = []
    seen_keys: set[tuple[str, str]] = set()
    try:
        cheats_root_resolved = cheats_root.resolve()
    except OSError:
        cheats_root_resolved = cheats_root

    def _consider_file(fpath: Path) -> None:
        name = fpath.name
        if not name or name.startswith(".") or name.startswith("._"):
            return
        sys_info = detect_cheat_system(fpath)
        if sys_info is None:
            return
        if allowed_systems is not None and sys_info.key not in allowed_systems:
            return
        stem = fpath.stem
        if not stem:
            return
        dedup_key = (sys_info.key, stem.casefold())
        if dedup_key in seen_keys:
            return
        seen_keys.add(dedup_key)
        cpath = canonical_cheat_path(cheats_root, sys_info, stem)
        cached = has_existing_cheat_file(cheats_root, sys_info, fpath, stem)
        jobs.append(CheatRomJob(sys_info, fpath, stem, cpath, cached))

    for target in targets:
        if not target.exists():
            continue
        if target.is_file():
            _consider_file(target)
            continue
        if not target.is_dir():
            continue

        if not recursive:
            try:
                for entry in sorted(target.iterdir(), key=lambda p: p.name.casefold()):
                    if entry.is_file():
                        _consider_file(entry)
            except OSError:
                pass
            continue

        for root_str, dirnames, filenames in os.walk(target):
            cur = Path(root_str)
            filtered_dirs: list[str] = []
            for dname in sorted(dirnames, key=str.casefold):
                dlow = dname.lower()
                if dname.startswith(".") or dlow in _BOXART_SKIP_DIRS:
                    continue
                child = cur / dname
                try:
                    if child.resolve() == cheats_root_resolved:
                        continue
                except OSError:
                    pass
                filtered_dirs.append(dname)
            dirnames[:] = filtered_dirs

            for fname in sorted(filenames, key=str.casefold):
                _consider_file(cur / fname)

    jobs.sort(key=lambda j: (j.system.key, j.rom_stem.casefold()))
    return jobs


def parse_cheat_systems_arg(spec: str | None) -> set[str] | None:
    """Parses a comma-separated --systems string into canonical CheatSystem keys."""
    if spec is None or not spec.strip():
        return None
    result: set[str] = set()
    unknown: list[str] = []
    for raw in spec.split(","):
        tok = re.sub(r"[\s_-]+", "", raw.strip().lower())
        if not tok:
            continue
        if tok == "all":
            return set(CHEAT_SYSTEM_BY_KEY.keys())
        canon = _SYSTEM_ALIASES.get(tok)
        if canon is None or canon not in CHEAT_SYSTEM_BY_KEY:
            unknown.append(raw.strip())
        else:
            result.add(canon)
    if unknown:
        valid = ", ".join(s.key for s in CHEAT_SYSTEMS)
        raise ValueError(f"Unsupported cheat system(s): {', '.join(unknown)}. Supported: {valid}")
    return result or None


def compute_rom_crcs(sys_key: str, rom_path: Path) -> tuple[int, int | None] | None:
    """Computes IEEE 802.3 CRC32(s) matching GemOS compute_rom_crcs (strips SNES SMC header; tracks NES headerless fallback)."""
    try:
        file_sz = rom_path.stat().st_size
        if file_sz <= 0:
            return None
        with rom_path.open("rb") as fh:
            if sys_key == "snes" and (file_sz % 1024) == 512:
                fh.seek(512)
            crc_full = 0
            crc_nohdr = 0
            track_nes_nohdr = False
            first_chunk = True
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                crc_full = zlib.crc32(chunk, crc_full)
                if first_chunk:
                    first_chunk = False
                    if sys_key == "nes" and len(chunk) >= 16 and chunk[:4] == b"NES\x1a":
                        track_nes_nohdr = True
                        if len(chunk) > 16:
                            crc_nohdr = zlib.crc32(chunk[16:], 0)
                elif track_nes_nohdr:
                    crc_nohdr = zlib.crc32(chunk, crc_nohdr)
        return (crc_full & 0xFFFFFFFF, (crc_nohdr & 0xFFFFFFFF) if track_nes_nohdr else None)
    except OSError:
        return None


def _detect_snes_mapping(fh: io.BufferedReader, smc_off: int, payload_size: int) -> int:
    """Detects SNES LoROM(0), HiROM(1), or ExHiROM(2) matching GemOS detect_snes_mapping."""
    cand_offs = (0x007FC0, 0x00FFC0, 0x40FFC0)
    best_map = 0
    best_score = -1
    for ci, cand in enumerate(cand_offs):
        if cand + 64 > payload_size:
            continue
        fh.seek(smc_off + cand)
        h = fh.read(64)
        if len(h) != 64:
            continue
        reset_vec = h[0x3C] | (h[0x3D] << 8)
        if reset_vec < 0x8000:
            continue
        op_off = smc_off + ((cand & ~0x7FFF) | (reset_vec & 0x7FFF))
        fh.seek(op_off)
        op_b = fh.read(1)
        op = op_b[0] if op_b else 0

        score = 0
        if op in (0x78, 0x18, 0x38, 0x9C, 0x4C, 0x5C):
            score += 8
        elif op in (0xC2, 0xE2, 0xAD, 0xAE, 0xAC, 0xAF, 0xA9, 0xA2, 0xA0, 0x20, 0x22):
            score += 4
        elif op in (0x40, 0x60, 0x6B, 0xCD, 0xEC, 0xCC):
            score -= 4
        elif op in (0x00, 0x02, 0xDB, 0x42, 0xFF):
            score -= 8

        comp = h[0x1C] | (h[0x1D] << 8)
        csum = h[0x1E] | (h[0x1F] << 8)
        if ((comp + csum) & 0xFFFF) == 0xFFFF and csum != 0 and comp != 0:
            score += 4

        mapper = h[0x15] & ~0x10
        if ci == 0 and mapper in (0x20, 0x22):
            score += 2
        elif ci == 1 and mapper == 0x21:
            score += 2
        elif ci == 2 and mapper == 0x25:
            score += 2
        if h[0x1A] == 0x33:
            score += 2
        if h[0x16] < 0x08:
            score += 1
        if h[0x17] < 0x10:
            score += 1
        if h[0x18] < 0x08:
            score += 1
        if h[0x19] < 14:
            score += 1

        if score < 0:
            score = 0
        if ci == 2 and score > 0:
            score += 4
        if score > best_score:
            best_score = score
            best_map = ci
    return best_map


def inspect_rom_header_meta(sys_key: str, rom_path: Path) -> tuple[int, str]:
    """Reads cartridge header revision (0..9 or -1) and region ('U'/'E'/'J'/'') matching GemOS inspect_rom_header_meta."""
    out_rev = -1
    out_region = ""
    try:
        rom_sz = rom_path.stat().st_size
        if rom_sz <= 0:
            return out_rev, out_region
        with rom_path.open("rb") as fh:
            if sys_key == "snes" and rom_sz >= 0x8000:
                smc_off = 512 if (rom_sz % 1024) == 512 else 0
                payload = rom_sz - smc_off
                smap = _detect_snes_mapping(fh, smc_off, payload)
                hdr_off = smc_off + (0x007FC0, 0x00FFC0, 0x40FFC0)[smap]
                if hdr_off + 64 <= rom_sz:
                    fh.seek(hdr_off)
                    h = fh.read(64)
                    if len(h) == 64:
                        if h[0x1B] <= 9:
                            out_rev = h[0x1B]
                        country = h[0x19]
                        if country == 0x00:
                            out_region = "J"
                        elif country == 0x01:
                            out_region = "U"
                        elif 0x02 <= country <= 0x0C:
                            out_region = "E"
            elif sys_key in ("gb", "gbc") and rom_sz >= 0x150:
                hdr = fh.read(0x150)
                if len(hdr) == 0x150:
                    if hdr[0x14C] <= 9:
                        out_rev = hdr[0x14C]
                    if hdr[0x14A] == 0x00:
                        out_region = "J"
            elif sys_key == "gba" and rom_sz >= 0xC0:
                hdr = fh.read(0xC0)
                if len(hdr) == 0xC0 and hdr[0xB2] == 0x96:
                    if hdr[0xBC] <= 9:
                        out_rev = hdr[0xBC]
                    rc = chr(hdr[0xAF]).upper()
                    if rc == "E":
                        out_region = "U"
                    elif rc == "J":
                        out_region = "J"
                    elif rc in ("P", "D", "F", "I", "S", "X", "Y"):
                        out_region = "E"
            elif sys_key == "md" and rom_sz >= 0x200:
                hdr = fh.read(0x200)
                if len(hdr) == 0x200:
                    if (rom_sz % 16384) == 512 and hdr[8] == 0xAA and hdr[9] == 0xBB:
                        return out_rev, out_region
                    for i in range(0x18B, 0x17F, -1):
                        if hdr[i] == ord("-") and 48 <= hdr[i + 1] <= 57 and 48 <= hdr[i + 2] <= 57:
                            rev = (hdr[i + 1] - 48) * 10 + (hdr[i + 2] - 48)
                            if 0 <= rev <= 9:
                                out_rev = rev
                            break
                    rmask = 0
                    single_char = hdr[0x1F1] in (ord(" "), 0)
                    c0 = hdr[0x1F0]
                    if single_char and ((48 <= c0 <= 57) or (65 <= c0 <= 70)):
                        nib = (c0 - 48) if c0 <= 57 else (c0 - 65 + 10)
                        rmask = (nib & 1) | ((nib & 4) >> 1) | ((nib & 8) >> 1)
                    elif hdr[0x1F0:0x1F3] == b"USA":
                        rmask = 2
                    elif hdr[0x1F0:0x1F3] == b"EUR":
                        rmask = 4
                    elif hdr[0x1F0:0x1F3] == b"JAP":
                        rmask = 1
                    else:
                        for b in hdr[0x1F0:0x1F3]:
                            if b == ord("J"):
                                rmask |= 1
                            elif b == ord("U"):
                                rmask |= 2
                            elif b == ord("E"):
                                rmask |= 4
                    if rmask == 2:
                        out_region = "U"
                    elif rmask == 4:
                        out_region = "E"
                    elif rmask == 1:
                        out_region = "J"
    except OSError:
        pass
    return out_rev, out_region


def extract_revision_tag(name: str) -> tuple[int, bool]:
    """Parses No-Intro/GoodTools revision tag like (Rev 1), (Rev A), (v1.1) matching GemOS extract_revision_tag."""
    n = len(name)
    i = 0
    while i < n:
        if name[i] != "(":
            i += 1
            continue
        j = name.find(")", i + 1)
        if j == -1:
            break
        tok = name[i + 1 : j].strip()
        tlow = tok.lower()
        tlen = len(tok)

        if tlen >= 5 and tlow.startswith("rev") and tok[3] in (" ", "."):
            rest = tok[4:].lstrip(" ")
            if rest:
                ch = rest[0]
                if ch.isdigit() and (len(rest) == 1 or rest[1] == " "):
                    return int(ch), True
                chl = ch.lower()
                if "a" <= chl <= "e" and (len(rest) == 1 or rest[1] == " "):
                    return (ord(chl) - ord("a")) + 1, True

        if tlen >= 3 and tlow[0] == "v" and tok[1] == "1":
            if tlen >= 4 and tok[2] == "." and tok[3].isdigit():
                return int(tok[3]), True
            if tlen == 3 and tok[2].isdigit():
                return int(tok[2]), True

        i = j + 1
    return 0, False


def canonical_rom_version_key(name: str, strip_device_tags: bool = True) -> tuple[str, tuple[str, ...], int]:
    """Computes a canonical (base_compact, normalized_tags, rev) key for comparing ROM vs cheat versions."""
    san = _sanitize_libretro_name(name)
    base_raw = _strip_rom_tags(san)
    _, base_compact = _tokenize_title(base_raw)
    rev, _ = extract_revision_tag(name)
    tags: list[str] = []
    for m in re.finditer(r"\(([^)]+)\)", name):
        raw_t = m.group(1).strip().lower()
        if not raw_t:
            continue
        if strip_device_tags and raw_t in _CHEAT_DEVICE_TAGS:
            continue
        if raw_t in _HW_ENHANCE_TAGS:
            continue
        if _REV_TAG_RE.match(raw_t):
            continue
        parts = [p.strip() for p in raw_t.split(",") if p.strip()]
        if parts and all(p in _CHEAT_REGION_WORDS for p in parts):
            norm_parts = []
            for p in parts:
                if p == "u":
                    norm_parts.append("usa")
                elif p == "e":
                    norm_parts.append("europe")
                elif p == "j":
                    norm_parts.append("japan")
                elif p == "w":
                    norm_parts.append("world")
                elif p == "ue":
                    norm_parts.extend(("europe", "usa"))
                elif p == "uj":
                    norm_parts.extend(("japan", "usa"))
                else:
                    norm_parts.append(p)
            tags.append("reg:" + ",".join(sorted(set(norm_parts))))
        else:
            tags.append(raw_t)
    return base_compact, tuple(sorted(tags)), rev


def _extract_cheat_region_set(name: str, region_hint: str = "") -> set[str]:
    regions: set[str] = set()
    for m in re.finditer(r"\(([^)]+)\)", name):
        parts = [p.strip().lower() for p in m.group(1).split(",") if p.strip()]
        if parts and all(p in _CHEAT_REGION_WORDS for p in parts):
            for p in parts:
                if p in ("u", "usa"):
                    regions.add("usa")
                elif p in ("e", "europe", "germany", "france", "spain", "italy", "uk", "netherlands", "sweden"):
                    regions.add("europe")
                elif p in ("j", "japan"):
                    regions.add("japan")
                elif p in ("w", "world"):
                    regions.add("world")
                elif p == "ue":
                    regions.update(("usa", "europe"))
                elif p == "uj":
                    regions.update(("usa", "japan"))
                else:
                    regions.add(p)
    if not regions and region_hint:
        if region_hint == "U":
            regions.add("usa")
        elif region_hint == "E":
            regions.add("europe")
        elif region_hint == "J":
            regions.add("japan")
    return regions


def are_cheat_regions_compatible(query_title: str, cand_name: str, region_hint: str = "") -> bool:
    """Returns True when the candidate cheat's region covers (or does not conflict with) the ROM's region."""
    q_reg = _extract_cheat_region_set(query_title, region_hint=region_hint)
    c_reg = _extract_cheat_region_set(cand_name)
    if not q_reg or not c_reg or "world" in q_reg or "world" in c_reg:
        return True
    return bool(q_reg & c_reg)


def is_exact_version_match(cand: str, id_name: str) -> bool:
    """Returns True if cand is the exact same ROM version as id_name (ignoring cheat-device, hardware-enhancement, '&'->'_', and region-order differences)."""
    if not id_name or "(rumbles)" in cand.lower():
        return False
    ck = canonical_rom_version_key(cand, strip_device_tags=True)
    ik = canonical_rom_version_key(id_name, strip_device_tags=False)
    return bool(ck[0]) and ck == ik


def parse_nointro_dat_text(raw_text: str) -> list[str]:
    """Parses a Libretro No-Intro .dat file into GemOS compact '<CRC8>|<SERIAL>|<Name>' lines."""
    lines_out: list[str] = []
    in_game = False
    cur_name = ""
    cur_serial = ""

    def _extract_quoted(s: str, to_upper: bool = False) -> str:
        q1 = s.find('"')
        if q1 == -1:
            return ""
        q2 = s.find('"', q1 + 1)
        val = s[q1 + 1 : q2] if q2 != -1 else s[q1 + 1 :]
        val = val.replace("|", "-")
        return val.upper() if to_upper else val

    for raw_line in raw_text.splitlines():
        p = raw_line.strip()
        if not p:
            continue
        if p.startswith("game (") or p == "game(":
            in_game = True
            cur_name = ""
            cur_serial = ""
            continue
        if p == ")":
            in_game = False
            continue
        if not in_game:
            continue

        if p.startswith("name ") or p.startswith("name\t"):
            cur_name = _extract_quoted(p[5:])[:239]
            continue
        if p.startswith("serial ") or p.startswith("serial\t"):
            cur_serial = _extract_quoted(p[7:], to_upper=True)[:15]
            continue
        if p.startswith("rom (") and cur_name:
            scan = p[5:]
            q1 = scan.find('"')
            if q1 != -1:
                q2 = scan.find('"', q1 + 1)
                if q2 != -1:
                    scan = scan[q2 + 1 :]
            crc_idx = scan.find(" crc ")
            if crc_idx == -1:
                continue
            crc_hex = scan[crc_idx + 5 : crc_idx + 13]
            if len(crc_hex) != 8 or any(c not in "0123456789abcdefABCDEF" for c in crc_hex):
                continue
            crc8 = crc_hex.upper()
            ser = cur_serial
            if not ser:
                sp = scan.find(" serial ")
                if sp != -1:
                    ser = _extract_quoted(scan[sp + 8 :], to_upper=True)[:15]
            lines_out.append(f"{crc8}|{ser}|{cur_name}")
    return lines_out


def parse_cheat_tree_entries(tree: list[Any]) -> list[str]:
    """Extracts cheat entry names from GitHub tree JSON (matching GemOS ChtTreeIndexCtx::emit_path)."""
    names: list[str] = []
    for item in tree:
        if not isinstance(item, dict):
            continue
        p = item.get("path", "")
        if not isinstance(p, str) or not p:
            continue
        if p.startswith(".") or "/" in p or "\n" in p:
            continue
        if len(p) > 4 and p[-4:].lower() == ".cht":
            stem = p[:-4]
        else:
            dot = p.rfind(".")
            if dot != -1:
                ext = p[dot + 1 :]
                if 1 <= len(ext) <= 6 and ext.isascii() and ext.isalpha():
                    continue
            stem = p
        if stem:
            names.append(stem)
    return names


def count_cheats_in_bytes(data: bytes) -> int:
    """Counts cheat entries in a Libretro .cht file (matching GemOS CheatEngine::count_cheats_in_file)."""
    count = 0
    for raw_line in data.splitlines():
        line = raw_line.decode("utf-8", errors="replace").lstrip(" \t")
        if line.startswith("cheats") and len(line) > 6 and line[6] in (" ", "\t", "="):
            eq = line.find("=")
            if eq != -1:
                m = re.match(r"\s*(\d+)", line[eq + 1 :])
                if m:
                    n = int(m.group(1))
                    if n > 0:
                        return min(n, MAX_CHEATS_PER_FILE)
        if line.startswith("cheat") and "_code" in line:
            count += 1
    return min(count, MAX_CHEATS_PER_FILE)


class _NoIntroDatIndex:
    """In-memory O(1) CRC32 -> No-Intro game name lookup backed by GemOS .dat_<sys>.txt."""

    def __init__(self, compact_lines: list[str]) -> None:
        self.crc_to_name: dict[str, str] = {}
        self.entry_count = 0
        for raw in compact_lines:
            line = raw.rstrip("\r\n")
            if len(line) <= 10 or line[8] != "|":
                continue
            bar2 = line.find("|", 9)
            if bar2 == -1 or bar2 + 1 >= len(line):
                continue
            crc8 = line[:8].upper()
            name = line[bar2 + 1 :]
            self.entry_count += 1
            if crc8 not in self.crc_to_name:
                self.crc_to_name[crc8] = name

    def lookup_crc(self, crc_primary: int, crc_fallback: int | None = None) -> str | None:
        hit = self.crc_to_name.get(f"{crc_primary:08X}")
        if hit is not None:
            return hit
        if crc_fallback is not None:
            return self.crc_to_name.get(f"{crc_fallback:08X}")
        return None


class _CheatCatalogIndex:
    """Pre-tokenized Libretro cheat catalog backed by GemOS .idx2_<sys>.txt."""

    def __init__(self, names: list[str]) -> None:
        self.names: list[str] = []
        self._lows: list[str] = []
        self._san_lows: list[str] = []
        self._toks: list[tuple[str, ...]] = []
        self._compacts: list[str] = []
        self._main_toks: list[tuple[str, ...]] = []
        self._main_compacts: list[str] = []
        self._has_subtitles: list[bool] = []
        self._unbrand_compacts: list[str] = []
        self._revs: list[int] = []
        self._ver_keys: list[tuple[str, tuple[str, ...], int]] = []
        self._token_map: dict[str, list[int]] = {}
        self._compact_map: dict[str, list[int]] = {}
        self._main_compact_map: dict[str, list[int]] = {}
        self._unbrand_compact_map: dict[str, list[int]] = {}

        for raw in names:
            name = raw.strip("\r\n")
            if not name:
                continue
            toks, compact = _tokenize_title(name)
            if not toks:
                continue
            main_toks, main_compact, has_sub, unbrand_compact = _extract_title_variants(name)
            idx = len(self.names)
            self.names.append(name)
            low = name.lower()
            self._lows.append(low)
            self._san_lows.append(_sanitize_libretro_name(low))
            self._toks.append(toks)
            self._compacts.append(compact)
            self._main_toks.append(main_toks)
            self._main_compacts.append(main_compact)
            self._has_subtitles.append(has_sub)
            self._unbrand_compacts.append(unbrand_compact)
            rev, _ = extract_revision_tag(name)
            self._revs.append(rev)
            self._ver_keys.append(canonical_rom_version_key(name, strip_device_tags=True))
            seen_toks: set[str] = set()
            for tok in toks:
                if tok not in seen_toks:
                    seen_toks.add(tok)
                    self._token_map.setdefault(tok, []).append(idx)
                if len(tok) >= 4 and tok.endswith("s"):
                    stem = tok[:-1]
                    if stem not in seen_toks:
                        seen_toks.add(stem)
                        self._token_map.setdefault(stem, []).append(idx)
            if len(compact) >= 2:
                self._compact_map.setdefault(compact, []).append(idx)
            if has_sub and main_compact:
                self._main_compact_map.setdefault(main_compact, []).append(idx)
            if unbrand_compact:
                self._unbrand_compact_map.setdefault(unbrand_compact, []).append(idx)

    def find_candidates(
        self,
        sys_key: str,
        query_title: str,
        target_rev: int = -1,
        region_hint: str = "",
        prefer_snes_wram: bool = True,
        max_candidates: int = MAX_CHEAT_CANDIDATES,
        allow_relaxed_substring: bool = False,
    ) -> list[CheatCandidate]:
        q_toks, q_compact = _tokenize_title(query_title)
        if not q_toks:
            return []

        q_base = _strip_rom_tags(query_title)
        q_has_sub = (" - " in q_base) or (": " in q_base)
        q_ver_key = canonical_rom_version_key(query_title, strip_device_tags=False)
        q_low = query_title.lower()
        q_san_low = _sanitize_libretro_name(q_low)
        q_wants_beta = "beta" in q_low
        q_wants_proto = "proto" in q_low
        q_wants_demo = "demo" in q_low
        q_wants_unl = ("unl" in q_low) or ("pirate" in q_low)
        q_wants_de = "(germany)" in q_low or "(de)" in q_low
        q_wants_fr = "(france)" in q_low or "(fr)" in q_low
        q_wants_es = "(spain)" in q_low or "(es)" in q_low
        q_wants_it = "(italy)" in q_low or "(it)" in q_low
        q_tag_eu = "(europe" in q_low or "(e)" in q_low or q_wants_de or q_wants_fr or q_wants_es or q_wants_it
        q_tag_jp = "(japan" in q_low or "(j)" in q_low or ", japan)" in q_low
        q_tag_us = "(usa" in q_low or "(u)" in q_low or ", usa)" in q_low
        q_wants_eu = q_tag_eu or (not q_tag_us and not q_tag_jp and region_hint == "E")
        q_wants_jp = q_tag_jp or (not q_tag_us and not q_tag_eu and region_hint == "J")
        q_wants_us = q_tag_us or (not q_tag_eu and not q_tag_jp and region_hint == "U")

        if allow_relaxed_substring:
            cand_indices = range(len(self.names))
        else:
            cand_set: set[int] = set()
            for tok in set(q_toks):
                cand_set.update(self._token_map.get(tok, ()))
                if len(tok) >= 4 and tok.endswith("s"):
                    cand_set.update(self._token_map.get(tok[:-1], ()))
            if len(q_compact) >= 2:
                cand_set.update(self._compact_map.get(q_compact, ()))
                cand_set.update(self._main_compact_map.get(q_compact, ()))
                cand_set.update(self._unbrand_compact_map.get(q_compact, ()))
            if len(q_toks) == 2 and len(q_toks[0]) >= 8 and q_toks[1] in _BUILD_EDITION_SUFFIXES:
                cand_set.update(self._compact_map.get(q_toks[0], ()))
            if not cand_set:
                return []
            cand_indices = cand_set

        q_len = len(q_toks)
        pool: list[tuple[int, str, int]] = []  # (score, name, non_exact_score)

        for idx in cand_indices:
            c_toks = self._toks[idx]
            c_compact = self._compacts[idx]
            c_low = self._lows[idx]
            name = self.names[idx]

            compact_exact = len(q_compact) >= 2 and q_compact == c_compact

            matched = 0
            fuzzy_stem_matches = 0
            q_used = 0
            c_used = 0
            for qi, qt in enumerate(q_toks):
                for ci, ct in enumerate(c_toks):
                    if c_used & (1 << ci):
                        continue
                    if qt == ct:
                        q_used |= 1 << qi
                        c_used |= 1 << ci
                        matched += 1
                        break

            # Secondary pass: singular/possessive stem match (e.g., "Ali's" -> "alis" matches "ali")
            for qi, qt in enumerate(q_toks):
                if q_used & (1 << qi):
                    continue
                for ci, ct in enumerate(c_toks):
                    if c_used & (1 << ci):
                        continue
                    if (len(qt) >= 4 and qt.endswith("s") and qt[:-1] == ct) or (
                        len(ct) >= 4 and ct.endswith("s") and ct[:-1] == qt
                    ):
                        q_used |= 1 << qi
                        c_used |= 1 << ci
                        matched += 1
                        fuzzy_stem_matches += 1
                        break

            score = 0
            if matched > 0 or compact_exact:
                # For cheats, mismatched sequel/year/edition numbers (e.g. "2", "V3", "2006", "I & II" vs "II")
                # point to a different ROM memory map and must be hard-rejected in automated matching.
                if not compact_exact and not allow_relaxed_substring and _has_sequel_digit_mismatch(q_toks, c_toks, q_used, c_used):
                    score = 0
                else:
                    score = (2000 * matched) // (q_len + len(c_toks)) - (fuzzy_stem_matches * 10)
                    if compact_exact:
                        score = max(score + 320, 1280)
                    elif matched == q_len and q_len >= 2:
                        score += 200
                        extra = len(c_toks) - matched
                        score -= min(extra * 22, 130)
                    elif len(c_compact) >= 6 and len(q_compact) >= 6 and q_len >= 2 and (q_compact in c_compact):
                        score += 90

            # Cheat-safe title-variant fallbacks (only when query itself has no subtitle to avoid cross-edition mismatches):
            if not q_has_sub and not allow_relaxed_substring:
                c_main_toks = self._main_toks[idx]
                c_main_compact = self._main_compacts[idx]
                c_has_sub = self._has_subtitles[idx]
                c_unbrand = self._unbrand_compacts[idx]

                # 1. Exact main-title match when catalog appends subtitle ("Lock'n Chase" -> "Lock n' Chase - Lock 'n' Chase")
                if c_has_sub and c_main_compact and len(q_compact) >= 4 and q_compact == c_main_compact:
                    extra_sub = max(0, len(c_toks) - len(c_main_toks))
                    score = max(score, 940 - min(extra_sub * 8, 64))

                # 2. Brand/creator possessive prefix stripped ("Muppets" -> "Jim Henson's Muppets")
                if c_unbrand and len(q_compact) >= 5 and q_compact == c_unbrand:
                    extra_all = max(0, len(c_toks) - q_len)
                    score = max(score, 900 - min(extra_all * 8, 64))

                # 3. Leading-phrase prefix on main title with no extra sequel digits ("Bases Loaded" -> "Bases Loaded for Game Boy")
                if (
                    q_len >= 2
                    and len(q_compact) >= 8
                    and len(c_main_toks) > q_len
                    and c_main_toks[:q_len] == q_toks
                    and not _has_disallowed_extra_digits(c_main_toks[q_len:])
                ):
                    extra_main = len(c_main_toks) - q_len
                    score = max(score, 860 - min(extra_main * 12, 60))

                # 4. Compound title + single edition/build tag ("xenocrisis_gold_v1_0_0" -> "Xeno Crisis")
                if q_len == 2 and len(q_toks[0]) >= 8 and q_toks[1] in _BUILD_EDITION_SUFFIXES and q_toks[0] == c_compact:
                    score = max(score, 900)

            if score < 760 and allow_relaxed_substring:
                all_tok_sub = all(qt in c_compact for qt in q_toks)
                compact_sub = len(q_compact) >= 2 and (q_compact in c_compact)
                raw_sub = len(q_low) >= 2 and (q_low in c_low)
                if all_tok_sub or compact_sub or raw_sub:
                    denom = max(len(c_compact), len(q_compact), 1)
                    cov = (200 * min(len(q_compact), denom)) // denom
                    sub_score = 780 + cov + (60 if compact_sub else 0) + (40 if raw_sub else 0)
                    if sub_score > score:
                        score = sub_score

            if score < 760:
                continue

            is_exact_ver = bool(self._ver_keys[idx][0]) and self._ver_keys[idx] == q_ver_key and "(rumbles)" not in c_low
            if c_low == q_low or self._san_lows[idx] == q_san_low:
                exact_bonus = 120
            elif is_exact_ver:
                exact_bonus = 80
            else:
                exact_bonus = 0

            # Region preference tie-breakers (including EU countries, (USA, Australia), and (USA, Japan) ordering)
            if q_wants_de and "(germany)" in c_low:
                score += 42
            elif q_wants_fr and "(france)" in c_low:
                score += 42
            elif q_wants_es and "(spain)" in c_low:
                score += 42
            elif q_wants_it and "(italy)" in c_low:
                score += 42
            elif q_wants_eu and ("(europe" in c_low or "(usa, europe)" in c_low):
                score += 38
            elif q_wants_jp and ("(japan" in c_low or ", japan)" in c_low):
                score += 38
            elif q_wants_us and ("(usa" in c_low or ", usa)" in c_low):
                score += 38
            elif "(usa)" in c_low:
                score += 30
            elif "(usa, europe)" in c_low:
                score += 28
            elif "(usa," in c_low:
                score += 26
            elif "(world)" in c_low:
                score += 24
            elif "(japan, usa)" in c_low or "(usa, japan)" in c_low:
                score += 18
            elif "(europe" in c_low:
                score += 16
            elif "(japan)" in c_low:
                score += 8

            # ROM revision tie-breaker
            if target_rev >= 0:
                c_rev = self._revs[idx]
                if target_rev > 0:
                    score += 180 if c_rev == target_rev else -90
                else:
                    score += 30 if c_rev == 0 else -120

            # Format preference tie-breakers within libretro-database
            is_gg = "(game genie)" in c_low
            is_par = "(pro action replay)" in c_low
            is_ar = (not is_par) and ("(action replay)" in c_low)
            is_gs = "(gameshark)" in c_low
            is_cb = "(code breaker)" in c_low
            is_xp = "(xploder)" in c_low
            is_diff = "(diff)" in c_low
            is_rumbles = "(rumbles)" in c_low
            is_plain_master = not (is_gg or is_par or is_ar or is_gs or is_cb or is_xp or is_diff or is_rumbles)

            if sys_key == "gba":
                if is_cb:
                    score += 60
                elif is_gs:
                    score += 35
                elif is_ar:
                    score += 30
            elif sys_key in ("gb", "gbc"):
                # On GB/GBC, plain master .cht files are Libretro's full merged sets (GameShark + Game Genie)
                if is_plain_master:
                    score += 55
                elif is_gs:
                    score += 40
                elif is_gg:
                    score += 36
                elif is_ar:
                    score += 25
                elif is_xp:
                    score -= 15
            elif sys_key == "snes":
                if prefer_snes_wram:
                    if is_plain_master:
                        score += 115
                    elif is_gg:
                        score += 90
                    elif is_par:
                        score += 85
                    elif is_ar:
                        score += 80
                    elif is_gs:
                        score += 70
                else:
                    if is_gg:
                        score += 95
                    elif is_plain_master:
                        score += 55
                    elif is_par:
                        score += 20
                    elif is_ar:
                        score -= 10
                    elif is_gs:
                        score -= 20
            elif sys_key == "md":
                if is_plain_master:
                    score += 115
                elif is_gg:
                    score += 90
                elif is_par:
                    score += 85
                elif is_ar:
                    score += 80
            else:
                if is_gg:
                    score += 95
                elif is_plain_master:
                    score += 40
                elif is_par:
                    score += 20
                elif is_gs:
                    score -= 20
                elif is_ar:
                    score -= 10

            if is_diff:
                score -= 25
            if not q_wants_beta and "(beta" in c_low:
                score -= 60
            if not q_wants_proto and "(proto" in c_low:
                score -= 60
            if not q_wants_demo and "(demo" in c_low:
                score -= 60
            if not q_wants_unl and ("(unl)" in c_low or "hack" in c_low):
                score -= 60
            if is_rumbles:
                score -= 400

            non_exact_score = score
            score += exact_bonus
            if score < 760:
                continue
            pool.append((score, name, non_exact_score))

        if not pool:
            return []

        # Sort descending by score, then ascending lexicographically by name (exact match to cheats.cpp)
        pool.sort(key=lambda item: (-item[0], item[1]))
        pool = pool[: max(1, max_candidates)]
        if pool[0][0] < 760:
            return []

        cutoff = 760 if allow_relaxed_substring else max(760, pool[0][2] - 350)
        out: list[CheatCandidate] = []
        for sc, nm, non_exact in pool:
            if non_exact >= cutoff or not out:
                out.append(CheatCandidate(nm, sc))
        return out


def format_cheat_recap(
    stats: CheatBatchStats,
    unresolved_ambiguous: list[AmbiguousCheatItem] | None = None,
) -> list[str]:
    """Formats a clean end-of-run recap of unresolved ambiguous ROMs, missing cheats, and errors."""
    ambig = list(unresolved_ambiguous if unresolved_ambiguous is not None else stats.ambiguous_items)
    ambig.sort(key=lambda item: (item.job.system.label.casefold(), item.job.rom_stem.casefold()))
    missing = sorted(stats.missing_items, key=lambda x: (x[0].casefold(), x[1].casefold()))
    errors = sorted(stats.error_items, key=lambda x: (x[0].casefold(), x[1].casefold()))
    if not ambig and not missing and not errors:
        return []

    parts: list[str] = []
    if ambig:
        parts.append(f"{len(ambig):,} needing review")
    parts.append(f"{len(missing):,} missing cheats")
    err_word = "error" if len(errors) == 1 else "errors"
    parts.append(f"{len(errors):,} {err_word}")

    lines = [
        "",
        "============================================================",
        f"CHEAT RECAP ({', '.join(parts)})",
        "============================================================",
    ]
    if ambig:
        lines.append(f"Multiple Candidate Versions — Needs Review ({len(ambig):,}):")
        for item in ambig:
            sr = item.search_result
            top_name = sr.candidates[0].name if sr.candidates else "-"
            lines.append(
                f"  - [{item.job.system.label}] {item.job.rom_stem} "
                f"({len(sr.candidates)} candidates; top: {top_name})"
            )
    if missing:
        if ambig:
            lines.append("")
        lines.append(f"Missing Cheats ({len(missing):,}):")
        for sys_label, rom_stem, crc_hex in missing:
            crc_note = f"  [CRC32: {crc_hex}]" if crc_hex else ""
            lines.append(f"  - [{sys_label}] {rom_stem}{crc_note}")
    if errors:
        if ambig or missing:
            lines.append("")
        lines.append(f"Errors ({len(errors):,}):")
        for sys_label, rom_stem, detail in errors:
            lines.append(f"  - [{sys_label}] {rom_stem}: {detail}")
    lines.append("============================================================")
    return lines


class CheatCacheEngine:
    """Concurrent GemOS cheat cache engine (No-Intro CRC32 + Libretro .cht catalog)."""

    def __init__(
        self,
        cheats_root: Path,
        refresh_indexes: bool = False,
        fetcher: Any | None = None,
    ) -> None:
        self.cheats_root = cheats_root
        self.refresh_indexes = refresh_indexes
        self.fetcher = fetcher if fetcher is not None else _KeepAliveFetcher(timeout=20.0)
        self._dat_indexes: dict[str, _NoIntroDatIndex | None] = {}
        self._cht_indexes: dict[str, _CheatCatalogIndex | None] = {}
        self._sys_locks: dict[str, threading.Lock] = {}
        self._meta_lock = threading.Lock()

    def _get_lock(self, key: str) -> threading.Lock:
        with self._meta_lock:
            lock = self._sys_locks.get(key)
            if lock is None:
                lock = threading.Lock()
                self._sys_locks[key] = lock
            return lock

    def dat_index_path(self, system: CheatSystem) -> Path:
        return self.cheats_root / f".dat_{system.key}.txt"

    def cheat_index_path(self, system: CheatSystem) -> Path:
        return self.cheats_root / f".idx2_{system.key}.txt"

    def ensure_dat_index(
        self,
        system: CheatSystem,
        log_fn: Callable[[str], None] = print,
        cancel_event: threading.Event | None = None,
    ) -> _NoIntroDatIndex | None:
        with self._get_lock(f"dat:{system.key}"):
            if system.key in self._dat_indexes:
                return self._dat_indexes[system.key]

            dat_path = self.dat_index_path(system)
            if not self.refresh_indexes and dat_path.is_file() and dat_path.stat().st_size > 16:
                try:
                    lines = dat_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    index = _NoIntroDatIndex(lines)
                    if index.entry_count > 0:
                        self._dat_indexes[system.key] = index
                        log_fn(f"[DAT] Loaded cached No-Intro {system.label} DAT ({index.entry_count:,} ROMs).")
                        return index
                except OSError:
                    pass

            enc_dir = _libretro_url_encode(system.libretro_dir)
            url = f"{LIBRETRO_DB_RAW_BASE}metadat/no-intro/{enc_dir}.dat"
            log_fn(f"[DAT] Downloading No-Intro {system.label} ROM database...")
            try:
                status, body, _ = self.fetcher.fetch(
                    url,
                    headers={"Accept-Encoding": "gzip"},
                    max_bytes=16 * 1024 * 1024,
                    cancel_event=cancel_event,
                )
                if status == 200 and len(body) > 32:
                    raw_bytes = gzip.decompress(body) if body[:2] == b"\x1f\x8b" else body
                    raw_text = raw_bytes.decode("utf-8", errors="replace")
                    compact = parse_nointro_dat_text(raw_text)
                    if compact:
                        dat_path.parent.mkdir(parents=True, exist_ok=True)
                        tmp = dat_path.with_name(f".tmp_{dat_path.name}.{threading.get_ident()}")
                        tmp.write_text("\n".join(compact) + "\n", encoding="utf-8")
                        os.replace(tmp, dat_path)
                        index = _NoIntroDatIndex(compact)
                        self._dat_indexes[system.key] = index
                        log_fn(f"[DAT] Cached No-Intro {system.label} DAT ({index.entry_count:,} ROMs).")
                        return index
                log_fn(f"[!] No-Intro {system.label} DAT unavailable (HTTP {status}); falling back to filename matching.")
            except Exception as exc:
                if str(exc) != "Cancelled":
                    log_fn(f"[!] No-Intro {system.label} DAT fetch failed ({exc}); falling back to filename matching.")

            self._dat_indexes[system.key] = None
            return None

    def ensure_cheat_index(
        self,
        system: CheatSystem,
        log_fn: Callable[[str], None] = print,
        cancel_event: threading.Event | None = None,
    ) -> _CheatCatalogIndex | None:
        with self._get_lock(f"cht:{system.key}"):
            if system.key in self._cht_indexes:
                return self._cht_indexes[system.key]

            idx_path = self.cheat_index_path(system)
            if not self.refresh_indexes and idx_path.is_file() and idx_path.stat().st_size > 16:
                try:
                    lines = idx_path.read_text(encoding="utf-8", errors="replace").splitlines()
                    index = _CheatCatalogIndex(lines)
                    if index.names:
                        self._cht_indexes[system.key] = index
                        log_fn(f"[IDX] Loaded cached Libretro {system.label} cheat catalog ({len(index.names):,} files).")
                        return index
                except OSError:
                    pass

            # Remove legacy v1 index cache just like GemOS ensure_cheat_index
            try:
                (self.cheats_root / f".idx_{system.key}.txt").unlink(missing_ok=True)
            except OSError:
                pass

            enc_dir = _libretro_url_encode(system.libretro_dir)
            url = f"{LIBRETRO_DB_API_BASE}{enc_dir}"
            log_fn(f"[IDX] Fetching Libretro {system.label} cheat catalog...")
            try:
                status, body, _ = self.fetcher.fetch(
                    url,
                    headers={
                        "Accept": "application/vnd.github+json",
                        "Accept-Encoding": "gzip",
                    },
                    max_bytes=16 * 1024 * 1024,
                    cancel_event=cancel_event,
                )
                if status == 200 and body:
                    raw_bytes = gzip.decompress(body) if body[:2] == b"\x1f\x8b" else body
                    data = json.loads(raw_bytes.decode("utf-8", errors="replace"))
                    tree = data.get("tree") if isinstance(data, dict) else None
                    if isinstance(tree, list):
                        names = parse_cheat_tree_entries(tree)
                        if names:
                            idx_path.parent.mkdir(parents=True, exist_ok=True)
                            tmp = idx_path.with_name(f".tmp_{idx_path.name}.{threading.get_ident()}")
                            tmp.write_text("\n".join(names) + "\n", encoding="utf-8")
                            os.replace(tmp, idx_path)
                            index = _CheatCatalogIndex(names)
                            self._cht_indexes[system.key] = index
                            log_fn(f"[IDX] Cached Libretro {system.label} cheat catalog ({len(index.names):,} files).")
                            return index
                log_fn(f"[!] Libretro {system.label} cheat catalog unavailable (HTTP {status}).")
            except Exception as exc:
                if str(exc) != "Cancelled":
                    log_fn(f"[!] Libretro {system.label} cheat catalog fetch failed ({exc}).")

            self._cht_indexes[system.key] = None
            return None

    def search_for_rom(
        self,
        job: CheatRomJob,
        prefer_snes_wram: bool = True,
        log_fn: Callable[[str], None] = print,
        cancel_event: threading.Event | None = None,
    ) -> CheatSearchResult:
        """Exact port of GemOS CheatEngine::search_for_rom (CRC32 + header rev/region + Libretro catalog)."""
        res = CheatSearchResult()
        eff = job.system
        hdr_rev, hdr_region = inspect_rom_header_meta(eff.key, job.rom_path)

        query_title = job.rom_stem
        target_rev = hdr_rev
        crc_matched = False
        matched_sys = eff

        crcs = compute_rom_crcs(eff.key, job.rom_path)
        if crcs is not None:
            crc_pri, crc_fb = crcs
            res.crc32_hex = f"{crc_pri:08X}"

            def _try_dat(dat_sys: CheatSystem) -> bool:
                nonlocal crc_matched, matched_sys, query_title, target_rev
                dat_idx = self.ensure_dat_index(dat_sys, log_fn=log_fn, cancel_event=cancel_event)
                if dat_idx is None:
                    return False
                dat_name = dat_idx.lookup_crc(crc_pri, crc_fb)
                if not dat_name:
                    return False
                crc_matched = True
                matched_sys = dat_sys
                query_title = dat_name
                dat_rev, explicit_rev = extract_revision_tag(dat_name)
                if explicit_rev:
                    target_rev = dat_rev
                elif hdr_rev >= 0 and any(
                    tag in dat_name.lower()
                    for tag in ("collection", "virtual console", "switch online", "town")
                ):
                    target_rev = hdr_rev
                else:
                    target_rev = 0
                return True

            if not _try_dat(eff):
                if eff.key == "gb":
                    _try_dat(CHEAT_SYSTEM_BY_KEY["gbc"])
                elif eff.key == "gbc":
                    _try_dat(CHEAT_SYSTEM_BY_KEY["gb"])

        if cancel_event and cancel_event.is_set():
            res.error_msg = "Cancelled"
            return res

        if not crc_matched:
            stem_rev, explicit_rev = extract_revision_tag(query_title)
            if explicit_rev:
                target_rev = stem_rev

        primary_idx = self.ensure_cheat_index(matched_sys, log_fn=log_fn, cancel_event=cancel_event)
        if cancel_event and cancel_event.is_set():
            res.error_msg = "Cancelled"
            return res
        if primary_idx is None:
            res.error_msg = "Catalog fetch failed"
            return res

        def _try_catalog(cat_sys: CheatSystem) -> bool:
            idx = self.ensure_cheat_index(cat_sys, log_fn=log_fn, cancel_event=cancel_event)
            if idx is None:
                return False
            cands = idx.find_candidates(
                cat_sys.key,
                query_title,
                target_rev=target_rev,
                region_hint=hdr_region,
                prefer_snes_wram=prefer_snes_wram,
                max_candidates=MAX_CHEAT_CANDIDATES,
            )
            if not cands and crc_matched and job.rom_stem != query_title:
                cands = idx.find_candidates(
                    cat_sys.key,
                    job.rom_stem,
                    target_rev=target_rev,
                    region_hint=hdr_region,
                    prefer_snes_wram=prefer_snes_wram,
                    max_candidates=MAX_CHEAT_CANDIDATES,
                )
            if cands:
                res.candidates = cands
                res.catalog_sys = cat_sys
                return True
            return False

        found = _try_catalog(matched_sys)
        if not found and eff.key in ("gb", "gbc"):
            alt_sys = CHEAT_SYSTEM_BY_KEY["gbc" if matched_sys.key == "gb" else "gb"]
            found = _try_catalog(alt_sys)

        res.ok = True
        res.crc_matched = crc_matched
        res.identified_name = query_title
        if not found or not res.candidates:
            res.error_msg = "No matching cheat file found"
            return res
        top_name = res.candidates[0].name
        res.exact_match = crc_matched and is_exact_version_match(top_name, query_title)
        if not res.exact_match and res.candidates[0].score >= 880 and "(rumbles)" not in top_name.lower():
            ver_keys = {
                canonical_rom_version_key(c.name, strip_device_tags=True)
                for c in res.candidates
                if "(rumbles)" not in c.name.lower()
            }
            if len(ver_keys) == 1:
                sole_key = next(iter(ver_keys))
                rev_ok = (target_rev < 0) or (sole_key[2] == target_rev)
                if rev_ok and are_cheat_regions_compatible(query_title, top_name, region_hint=hdr_region):
                    res.exact_match = True
        return res

    def search_catalog_by_query(
        self,
        system: CheatSystem,
        query: str,
        prefer_snes_wram: bool = True,
        log_fn: Callable[[str], None] = print,
        cancel_event: threading.Event | None = None,
    ) -> CheatSearchResult:
        """Exact port of GemOS CheatEngine::search_catalog_by_query (manual relaxed search)."""
        res = CheatSearchResult()
        q = query.strip()
        if not q:
            res.ok = True
            res.error_msg = "Enter a game title to search"
            return res

        primary_idx = self.ensure_cheat_index(system, log_fn=log_fn, cancel_event=cancel_event)
        if primary_idx is None:
            res.error_msg = "Catalog fetch failed"
            return res

        def _try_manual(cat_sys: CheatSystem) -> bool:
            idx = self.ensure_cheat_index(cat_sys, log_fn=log_fn, cancel_event=cancel_event)
            if idx is None:
                return False
            cands = idx.find_candidates(
                cat_sys.key,
                q,
                target_rev=-1,
                region_hint="",
                prefer_snes_wram=prefer_snes_wram,
                max_candidates=MAX_CHEAT_CANDIDATES,
                allow_relaxed_substring=True,
            )
            if cands:
                res.candidates = cands
                res.catalog_sys = cat_sys
                return True
            return False

        found = _try_manual(system)
        if not found and system.key in ("gb", "gbc"):
            alt_sys = CHEAT_SYSTEM_BY_KEY["gbc" if system.key == "gb" else "gb"]
            found = _try_manual(alt_sys)

        res.ok = True
        res.identified_name = q
        if not found:
            res.error_msg = "No matching cheat file found"
        return res

    def download_candidate(
        self,
        job: CheatRomJob,
        candidate_name: str,
        catalog_sys: CheatSystem | None = None,
        cancel_event: threading.Event | None = None,
    ) -> tuple[bool, int, str]:
        """Downloads a Libretro .cht file (falling back to bare extensionless name on 404) and saves atomically."""
        csys = catalog_sys if catalog_sys is not None else job.system
        enc_dir = _libretro_url_encode(csys.libretro_dir)
        enc_name = _libretro_url_encode(candidate_name)
        base_url = f"{LIBRETRO_DB_RAW_BASE}cht/{enc_dir}/{enc_name}"

        last_status = 0
        body = b""
        for attempt in range(2):
            if cancel_event and cancel_event.is_set():
                return False, 0, "Cancelled"
            url = f"{base_url}.cht" if attempt == 0 else base_url
            try:
                status, data, _ = self.fetcher.fetch(
                    url,
                    max_bytes=MAX_CHEAT_DOWNLOAD_BYTES,
                    cancel_event=cancel_event,
                )
                last_status = status
                if status == 200 and len(data) > 12:
                    body = data
                    break
                if status != 404:
                    break
            except Exception as exc:
                if str(exc) == "Cancelled":
                    return False, 0, "Cancelled"
                return False, 0, str(exc)

        if not body:
            err = "Cheat file missing upstream (404)" if last_status == 404 else f"Network download error (HTTP {last_status})"
            return False, 0, err

        try:
            job.cheat_path.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = job.cheat_path.with_name(f".tmp_{job.cheat_path.name}.{threading.get_ident()}")
            try:
                tmp_path.write_bytes(body)
                os.replace(tmp_path, job.cheat_path)
            except Exception:
                tmp_path.unlink(missing_ok=True)
                raise
        except OSError as exc:
            return False, 0, f"Failed to save .cht file: {exc}"

        cheat_count = count_cheats_in_bytes(body)
        return True, cheat_count, f"{candidate_name} ({cheat_count} cheats)"

    def cache_job(
        self,
        job: CheatRomJob,
        overwrite: bool = False,
        prefer_snes_wram: bool = True,
        log_fn: Callable[[str], None] = print,
        cancel_event: threading.Event | None = None,
    ) -> tuple[str, str, CheatSearchResult | None]:
        """Processes a single ROM: auto-downloads exact CRC/unique matches, defers ambiguous multi-candidate ROMs."""
        if cancel_event and cancel_event.is_set():
            return "cancelled", "", None
        if not overwrite and has_existing_cheat_file(self.cheats_root, job.system, job.rom_path, job.rom_stem):
            return "skipped", "already cached", None

        sr = self.search_for_rom(job, prefer_snes_wram=prefer_snes_wram, log_fn=log_fn, cancel_event=cancel_event)
        if cancel_event and cancel_event.is_set():
            return "cancelled", "", sr
        if not sr.ok:
            return "error", sr.error_msg or "Catalog lookup failed", sr
        if not sr.candidates:
            return "not_found", sr.error_msg or "no match", sr

        # Auto-download unambiguous single candidate, hash-verified exact version, or single-ROM-version device set.
        # Otherwise (multiple competing ROM regions/revisions and hash could not uniquely identify exact version), defer to end.
        if len(sr.candidates) == 1 or sr.exact_match:
            chosen = sr.candidates[0].name
            ok, _cnt, detail = self.download_candidate(job, chosen, catalog_sys=sr.catalog_sys, cancel_event=cancel_event)
            if not ok:
                if detail == "Cancelled":
                    return "cancelled", "", sr
                return "error", detail, sr
            tag = (
                "downloaded_crc"
                if (sr.crc_matched and is_exact_version_match(chosen, sr.identified_name))
                else "downloaded_unique"
            )
            return tag, detail, sr

        return "ambiguous", f"{len(sr.candidates)} candidates (deferred for review)", sr

    def cache_batch(
        self,
        jobs: list[CheatRomJob],
        overwrite: bool = False,
        prefer_snes_wram: bool = True,
        max_workers: int = 8,
        cancel_event: threading.Event | None = None,
        log_fn: Callable[[str], None] = print,
        progress_fn: Callable[[CheatBatchStats, CheatRomJob | None, str, str], None] | None = None,
    ) -> CheatBatchStats:
        """Concurrently hashes and caches cheats for all jobs, setting aside ambiguous multi-candidate ROMs."""
        t0 = time.monotonic()
        stats = CheatBatchStats(total=len(jobs))
        pending: list[CheatRomJob] = []

        for job in jobs:
            if not overwrite and job.already_cached:
                stats.processed += 1
                stats.skipped_cached += 1
            else:
                pending.append(job)

        if progress_fn is not None:
            progress_fn(stats.snapshot(), None, "init", "")

        if not pending:
            stats.elapsed_sec = time.monotonic() - t0
            return stats

        workers = max(1, min(16, max_workers))
        needed_systems: list[CheatSystem] = []
        seen_sys: set[str] = set()
        for job in pending:
            for s in (
                (job.system, CHEAT_SYSTEM_BY_KEY["gbc"])
                if job.system.key == "gb"
                else (job.system, CHEAT_SYSTEM_BY_KEY["gb"])
                if job.system.key == "gbc"
                else (job.system,)
            ):
                if s.key not in seen_sys:
                    seen_sys.add(s.key)
                    needed_systems.append(s)

        try:
            # Pre-warm No-Intro DATs and Libretro cheat catalogs in parallel (max 4 concurrent fetches)
            with concurrent.futures.ThreadPoolExecutor(max_workers=min(4, max(1, len(needed_systems)))) as idx_pool:
                idx_futs = []
                for s in needed_systems:
                    idx_futs.append(idx_pool.submit(self.ensure_dat_index, s, log_fn, cancel_event))
                    idx_futs.append(idx_pool.submit(self.ensure_cheat_index, s, log_fn, cancel_event))
                for fut in concurrent.futures.as_completed(idx_futs):
                    fut.result()

            if cancel_event and cancel_event.is_set():
                stats.cancelled = True
                stats.elapsed_sec = time.monotonic() - t0
                return stats

            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                fut_to_job = {
                    pool.submit(self.cache_job, job, overwrite, prefer_snes_wram, log_fn, cancel_event): job
                    for job in pending
                }
                for fut in concurrent.futures.as_completed(fut_to_job):
                    job = fut_to_job[fut]
                    sr: CheatSearchResult | None = None
                    try:
                        outcome, detail, sr = fut.result()
                    except Exception as exc:
                        outcome, detail = "error", str(exc)

                    if outcome == "cancelled":
                        stats.cancelled = True
                    else:
                        stats.processed += 1
                        if outcome == "downloaded_crc":
                            stats.downloaded += 1
                            stats.crc_matched += 1
                        elif outcome == "downloaded_unique":
                            stats.downloaded += 1
                        elif outcome == "skipped":
                            stats.skipped_cached += 1
                        elif outcome == "ambiguous":
                            stats.ambiguous += 1
                            if sr is not None:
                                stats.ambiguous_items.append(AmbiguousCheatItem(job, sr))
                        elif outcome == "not_found":
                            stats.not_found += 1
                            crc_hex = sr.crc32_hex if sr is not None else ""
                            stats.missing_items.append((job.system.label, job.rom_stem, crc_hex))
                            stats.missing_jobs.append((job, crc_hex))
                        else:
                            stats.errors += 1
                            stats.error_items.append((job.system.label, job.rom_stem, detail or "unknown error"))

                    if progress_fn is not None:
                        stats.elapsed_sec = time.monotonic() - t0
                        progress_fn(stats.snapshot(), job, outcome, detail)
        finally:
            self.fetcher.close_all()

        if cancel_event and cancel_event.is_set():
            stats.cancelled = True
        stats.ambiguous_items.sort(key=lambda item: (item.job.system.label.casefold(), item.job.rom_stem.casefold()))
        stats.missing_items.sort(key=lambda item: (item[0].casefold(), item[1].casefold()))
        stats.missing_jobs.sort(key=lambda item: (item[0].system.label.casefold(), item[0].rom_stem.casefold()))
        stats.error_items.sort(key=lambda item: (item[0].casefold(), item[1].casefold()))
        stats.elapsed_sec = time.monotonic() - t0
        return stats


def run_cli_cheat_cache(
    targets: list[Path],
    cheats_root: Path,
    allowed_systems: set[str] | None = None,
    overwrite: bool = False,
    refresh_indexes: bool = False,
    prefer_snes_wram: bool = True,
    workers: int = 8,
    recursive: bool = True,
    interactive: bool = True,
    log_fn: Callable[[str], None] = print,
    input_fn: Callable[[str], str] = input,
) -> int:
    """Headless/interactive CLI entrypoint for caching GemOS Libretro .cht cheat files."""
    missing = [str(p) for p in targets if not p.exists()]
    if missing:
        log_fn(f"[ERR] Target path(s) not found: {', '.join(missing)}")
        return 1

    log_fn(f"Scanning for cheat-capable ROMs ({', '.join(str(p) for p in targets)})...")
    jobs = scan_roms_for_cheats(
        targets,
        cheats_root=cheats_root,
        allowed_systems=allowed_systems,
        recursive=recursive,
    )
    if not jobs:
        log_fn("No supported ROM files found.")
        return 0

    by_sys: dict[str, int] = {}
    cached_cnt = 0
    for j in jobs:
        by_sys[j.system.label] = by_sys.get(j.system.label, 0) + 1
        if j.already_cached:
            cached_cnt += 1
    breakdown = ", ".join(f"{k}: {v}" for k, v in sorted(by_sys.items()))
    to_cache = len(jobs) if overwrite else (len(jobs) - cached_cnt)
    log_fn(
        f"Found {len(jobs)} ROM(s) [{breakdown}] — {cached_cnt} cached, {to_cache} to check -> {cheats_root}"
    )

    engine = CheatCacheEngine(cheats_root=cheats_root, refresh_indexes=refresh_indexes)

    def _on_progress(_stats: CheatBatchStats, job: CheatRomJob | None, outcome: str, detail: str) -> None:
        if job is None:
            return
        if outcome == "downloaded_crc":
            log_fn(f"[CRC] [{job.system.label}] {job.rom_stem} -> {detail}")
        elif outcome == "downloaded_unique":
            log_fn(f"[OK] [{job.system.label}] {job.rom_stem} -> {detail}")
        elif outcome == "ambiguous":
            log_fn(f"[?] [{job.system.label}] {job.rom_stem} -> {detail}")
        elif outcome == "not_found":
            log_fn(f"[--] [{job.system.label}] {job.rom_stem} (no match)")
        elif outcome == "error":
            log_fn(f"[ERR] [{job.system.label}] {job.rom_stem}: {detail}")

    stats = engine.cache_batch(
        jobs,
        overwrite=overwrite,
        prefer_snes_wram=prefer_snes_wram,
        max_workers=workers,
        log_fn=log_fn,
        progress_fn=_on_progress,
    )
    log_fn(
        f"Batch done in {stats.elapsed_sec:.1f}s — Cached: {stats.downloaded} (CRC exact: {stats.crc_matched}), "
        f"Existing: {stats.skipped_cached}, Needs Review: {stats.ambiguous}, "
        f"Not Found: {stats.not_found}, Errors: {stats.errors}"
    )

    unresolved: list[AmbiguousCheatItem] = list(stats.ambiguous_items)
    if unresolved and interactive and sys.stdin.isatty():
        remaining: list[AmbiguousCheatItem] = []
        log_fn(f"\nReviewing {len(unresolved)} ROM(s) with multiple candidate versions (ROM hash did not uniquely match):")
        quit_review = False
        for idx, item in enumerate(unresolved, start=1):
            if quit_review:
                remaining.append(item)
                continue
            sr = item.search_result
            crc_info = f"CRC32 {sr.crc32_hex}" if sr.crc32_hex else "CRC unavailable"
            if sr.crc_matched and sr.identified_name:
                crc_info += f" -> No-Intro: {sr.identified_name}"
            else:
                crc_info += " (not in No-Intro DAT)"
            log_fn(f"\n[{idx}/{len(unresolved)}] [{item.job.system.label}] {item.job.rom_stem}")
            log_fn(f"  {crc_info}")
            for ci, cand in enumerate(sr.candidates, start=1):
                rec_tag = "  (recommended)" if ci == 1 else ""
                log_fn(f"  {ci:2d}. {cand.name}{rec_tag}")
            while True:
                try:
                    raw_ans = input_fn(f"Pick 1-{len(sr.candidates)}, [s]kip, or [q]uit remaining: ").strip().lower()
                except (EOFError, KeyboardInterrupt):
                    quit_review = True
                    remaining.append(item)
                    break
                if raw_ans in ("", "s", "skip"):
                    remaining.append(item)
                    break
                if raw_ans in ("q", "quit"):
                    quit_review = True
                    remaining.append(item)
                    break
                if raw_ans.isdigit():
                    pick = int(raw_ans)
                    if 1 <= pick <= len(sr.candidates):
                        chosen_name = sr.candidates[pick - 1].name
                        ok, _cnt, detail = engine.download_candidate(
                            item.job, chosen_name, catalog_sys=sr.catalog_sys
                        )
                        if ok:
                            stats.downloaded += 1
                            log_fn(f"[OK] [{item.job.system.label}] {item.job.rom_stem} -> {detail}")
                        else:
                            stats.errors += 1
                            stats.error_items.append((item.job.system.label, item.job.rom_stem, detail))
                            log_fn(f"[ERR] [{item.job.system.label}] {item.job.rom_stem}: {detail}")
                        break
                log_fn("Invalid selection; enter a candidate number, 's' to skip, or 'q' to stop reviewing.")
        engine.fetcher.close_all()
        unresolved = remaining

    for line in format_cheat_recap(stats, unresolved_ambiguous=unresolved):
        log_fn(line)
    return 1 if stats.errors > 0 and stats.downloaded == 0 else 0


def launch_gui() -> None:
    """Point-and-click desktop UI for managing Game Bub cores, GemOS RAW box art, and GemOS cheats."""
    import tkinter as tk
    import tkinter.font as tkfont
    from tkinter import filedialog, messagebox, scrolledtext, ttk

    root = tk.Tk()
    root.title(f"GemOS Updater v{__version__}")
    root.geometry("940x720")
    root.minsize(760, 540)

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
    title_font_family = "Segoe UI" if "Segoe UI" in tkfont.families() else "TkDefaultFont"

    style.configure("TNotebook", background=bg_main, borderwidth=0)
    style.configure("TNotebook.Tab", padding=(14, 6), font=(title_font_family, 10, "bold"))

    # --- Shared Top Header ---
    header_bar = tk.Frame(root, bg=bg_main, padx=16)
    header_bar.pack(fill="x", pady=(12, 6))

    tk.Label(
        header_bar,
        text=f"GemOS Updater v{__version__}",
        font=(title_font_family, 16, "bold"),
        bg=bg_main,
        fg=text_dark,
    ).pack(anchor="w")

    tk.Label(
        header_bar,
        text="Manage Game Bub FPGA cores (cores.gamebub.net), GemOS RAW box art, and GemOS cheats",
        font=("TkDefaultFont", 9),
        bg=bg_main,
        fg=text_muted,
    ).pack(anchor="w", pady=(2, 0))

    notebook = ttk.Notebook(root)
    notebook.pack(fill="both", expand=True, padx=12, pady=(4, 10))

    core_tab = tk.Frame(notebook, bg=bg_main)
    art_tab = tk.Frame(notebook, bg=bg_main)
    cheat_tab = tk.Frame(notebook, bg=bg_main)
    notebook.add(core_tab, text="  Core Updater  ")
    notebook.add(art_tab, text="  Box Art Scraper  ")
    notebook.add(cheat_tab, text="  Cheat Cache  ")

    # =========================================================================
    # TAB 1: Core Updater
    # =========================================================================
    all_items: list[CoreItem] = []
    selected_ids: set[str] = set()
    check_vars: dict[str, tk.BooleanVar] = {}
    card_registry: dict[str, tuple[tk.Frame, list[tk.Widget]]] = {}
    last_canvas_width = 0
    busy = False
    search_debounce_id: str | None = None
    resize_debounce_id: str | None = None

    top_bar = tk.Frame(core_tab, bg=bg_main, padx=12, pady=10)
    top_bar.pack(fill="x")

    tk.Label(
        top_bar,
        text=f"SD Card Cores Folder: {CORES_DIR}",
        font=("TkDefaultFont", 9),
        bg=bg_main,
        fg=text_muted,
    ).pack(anchor="w", pady=(0, 6))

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

    list_frame = tk.Frame(core_tab, bg=bg_main, padx=12)
    list_frame.pack(fill="both", expand=True)

    canvas = tk.Canvas(list_frame, bg=bg_main, highlightthickness=0)
    scrollbar = ttk.Scrollbar(list_frame, orient="vertical", command=canvas.yview)
    cards_container = tk.Frame(canvas, bg=bg_main)

    cards_window = canvas.create_window((0, 0), window=cards_container, anchor="nw")
    canvas.configure(yscrollcommand=scrollbar.set)

    canvas.pack(side="left", fill="both", expand=True)
    scrollbar.pack(side="right", fill="y")

    bottom_area = tk.Frame(core_tab, bg=bg_main, padx=12, pady=10)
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
        if notebook.select() != str(core_tab):
            return
        w = getattr(event, "widget", None)
        if _widget_inside(w, log_box) or isinstance(w, (tk.Text, tk.Listbox)):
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
            for item in chosen:
                if not item.remote:
                    append_log(f"[!] '{item.core_id}' is local-only and not listed on cores.gamebub.net.")
                    failed_ids.append(item.core_id)
                    continue
                if install_or_update_core(item.remote, installed_now.get(item.core_id), log_fn=append_log):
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
                        "Completed with Errors",
                        f"Installed/updated {len(succeeded_ids)} core(s); {len(failed_ids)} failed. See log for details.",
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

    # =========================================================================
    # TAB 2: GemOS Box Art Scraper
    # =========================================================================
    art_busy = False
    art_cancel_event = threading.Event()
    art_ui_lock = threading.Lock()
    art_log_queue: deque[str] = deque()
    art_pending_callbacks: deque[Callable[[], None]] = deque()
    art_latest_stats: ScrapeStats | None = None
    art_flush_id: str | None = None
    selected_folders: list[Path] = []

    art_sd_root_var = tk.StringVar(value=str(SCRIPT_DIR))
    art_out_var = tk.StringVar(value=f"Output: {ART_DIR}  (GemOS GBAR • 140×140 ARGB1555 .raw)")
    art_scope_var = tk.StringVar(value="sd")
    art_recursive_var = tk.BooleanVar(value=True)
    art_skip_existing_var = tk.BooleanVar(value=True)
    art_refresh_idx_var = tk.BooleanVar(value=False)
    art_workers_var = tk.StringVar(value="8")
    art_status_var = tk.StringVar(
        value="Ready — scrape the entire SD card or choose specific ROM folders, then click Start Scraping."
    )
    art_sys_vars: dict[str, tk.BooleanVar] = {
        s.key: tk.BooleanVar(value=True) for s in BOXART_SYSTEMS
    }

    art_container = tk.Frame(art_tab, bg=bg_main, padx=12, pady=10)
    art_container.pack(fill="both", expand=True)

    # Card 1: SD Card Root & Output Format
    sd_card = tk.Frame(
        art_container,
        bg=card_bg,
        highlightbackground=card_border,
        highlightthickness=1,
        padx=12,
        pady=10,
    )
    sd_card.pack(fill="x", pady=(0, 8))

    sd_row = tk.Frame(sd_card, bg=card_bg)
    sd_row.pack(fill="x")

    tk.Label(
        sd_row,
        text="SD Card Root:",
        bg=card_bg,
        fg=text_dark,
        font=("TkDefaultFont", 10, "bold"),
    ).pack(side="left")

    sd_path_lbl = tk.Label(
        sd_row,
        textvariable=art_sd_root_var,
        bg=card_bg,
        fg=text_dark,
        font=("TkDefaultFont", 9),
        anchor="w",
    )
    sd_path_lbl.pack(side="left", padx=(8, 8), fill="x", expand=True)

    change_sd_btn = ttk.Button(sd_row, text="Change SD Root...")
    change_sd_btn.pack(side="right")

    tk.Label(
        sd_card,
        textvariable=art_out_var,
        bg=card_bg,
        fg=text_muted,
        font=("TkDefaultFont", 9),
        anchor="w",
    ).pack(fill="x", pady=(4, 0))

    # Card 2: Scope, Folder Picker, Systems & Options
    cfg_card = tk.Frame(
        art_container,
        bg=card_bg,
        highlightbackground=card_border,
        highlightthickness=1,
        padx=12,
        pady=10,
    )
    cfg_card.pack(fill="x", pady=(0, 8))

    scope_row = tk.Frame(cfg_card, bg=card_bg)
    scope_row.pack(fill="x", pady=(0, 6))

    tk.Label(
        scope_row,
        text="Scrape Target:",
        bg=card_bg,
        fg=text_dark,
        font=("TkDefaultFont", 10, "bold"),
    ).pack(side="left", padx=(0, 10))

    scope_sd_rb = ttk.Radiobutton(
        scope_row,
        text="Entire SD Card (all supported ROM folders)",
        value="sd",
        variable=art_scope_var,
    )
    scope_sd_rb.pack(side="left", padx=(0, 14))

    scope_folders_rb = ttk.Radiobutton(
        scope_row,
        text="Selected Folders",
        value="folders",
        variable=art_scope_var,
    )
    scope_folders_rb.pack(side="left")

    folder_section = tk.Frame(cfg_card, bg=card_bg)
    folder_section.pack(fill="x", pady=(2, 8))

    folder_list_wrap = tk.Frame(folder_section, bg=card_bg)
    folder_list_wrap.pack(side="left", fill="both", expand=True)

    folder_listbox = tk.Listbox(
        folder_list_wrap,
        height=4,
        selectmode="extended",
        font=("TkDefaultFont", 9),
        activestyle="none",
        highlightthickness=1,
        highlightbackground=card_border,
        relief="flat",
    )
    folder_sb = ttk.Scrollbar(folder_list_wrap, orient="vertical", command=folder_listbox.yview)
    folder_listbox.configure(yscrollcommand=folder_sb.set)
    folder_listbox.pack(side="left", fill="both", expand=True)
    folder_sb.pack(side="right", fill="y")

    folder_btn_col = tk.Frame(folder_section, bg=card_bg, padx=8)
    folder_btn_col.pack(side="right", fill="y")

    add_folder_btn = ttk.Button(folder_btn_col, text="Add Folder...", width=15)
    add_folder_btn.pack(fill="x", pady=(0, 4))

    rm_folder_btn = ttk.Button(folder_btn_col, text="Remove Selected", width=15)
    rm_folder_btn.pack(fill="x", pady=(0, 4))

    clear_folders_btn = ttk.Button(folder_btn_col, text="Clear List", width=15)
    clear_folders_btn.pack(fill="x", pady=(0, 4))

    recursive_cb = tk.Checkbutton(
        folder_btn_col,
        text="Include subfolders",
        variable=art_recursive_var,
        bg=card_bg,
        activebackground=card_bg,
        fg=text_dark,
        font=("TkDefaultFont", 9),
    )
    recursive_cb.pack(anchor="w")

    # Supported Systems checkboxes
    sys_row = tk.Frame(cfg_card, bg=card_bg)
    sys_row.pack(fill="x", pady=(2, 6))

    tk.Label(
        sys_row,
        text="Systems:",
        bg=card_bg,
        fg=text_dark,
        font=("TkDefaultFont", 10, "bold"),
    ).pack(side="left", padx=(0, 8))

    sys_checkbuttons: list[tk.Checkbutton] = []
    for sys_info in BOXART_SYSTEMS:
        cb = tk.Checkbutton(
            sys_row,
            text=sys_info.label,
            variable=art_sys_vars[sys_info.key],
            bg=card_bg,
            activebackground=card_bg,
            fg=text_dark,
            font=("TkDefaultFont", 9),
        )
        cb.pack(side="left", padx=(0, 6))
        sys_checkbuttons.append(cb)

    sys_none_btn = ttk.Button(sys_row, text="None", width=6)
    sys_none_btn.pack(side="right", padx=(4, 0))
    sys_all_btn = ttk.Button(sys_row, text="All", width=5)
    sys_all_btn.pack(side="right")

    # Speed & cache options row
    opt_row = tk.Frame(cfg_card, bg=card_bg)
    opt_row.pack(fill="x")

    skip_existing_cb = tk.Checkbutton(
        opt_row,
        text="Skip ROMs that already have .raw art",
        variable=art_skip_existing_var,
        bg=card_bg,
        activebackground=card_bg,
        fg=text_dark,
        font=("TkDefaultFont", 9),
    )
    skip_existing_cb.pack(side="left", padx=(0, 14))

    refresh_idx_cb = tk.Checkbutton(
        opt_row,
        text="Refresh cached indexes",
        variable=art_refresh_idx_var,
        bg=card_bg,
        activebackground=card_bg,
        fg=text_dark,
        font=("TkDefaultFont", 9),
    )
    refresh_idx_cb.pack(side="left", padx=(0, 14))

    workers_spin = ttk.Spinbox(opt_row, from_=1, to=16, width=4, textvariable=art_workers_var)
    workers_spin.pack(side="right")
    tk.Label(
        opt_row,
        text="Parallel Workers:",
        bg=card_bg,
        fg=text_dark,
        font=("TkDefaultFont", 9),
    ).pack(side="right", padx=(0, 6))

    # Action buttons + progress bar + status
    art_action_row = tk.Frame(art_container, bg=bg_main)
    art_action_row.pack(fill="x", pady=(0, 6))

    scan_roms_btn = ttk.Button(art_action_row, text="Scan ROMs")
    scan_roms_btn.pack(side="left", padx=(0, 8))

    start_scrape_btn = ttk.Button(art_action_row, text="Start Scraping")
    start_scrape_btn.pack(side="left", padx=(0, 8))

    cancel_scrape_btn = ttk.Button(art_action_row, text="Cancel", state="disabled")
    cancel_scrape_btn.pack(side="left", padx=(0, 8))

    clear_art_log_btn = ttk.Button(art_action_row, text="Clear Log")
    clear_art_log_btn.pack(side="right")

    art_progress = ttk.Progressbar(art_container, orient="horizontal", mode="determinate", maximum=100)
    art_progress.pack(fill="x", pady=(0, 4))

    art_status_lbl = tk.Label(
        art_container,
        textvariable=art_status_var,
        bg=bg_main,
        fg=text_dark,
        font=("TkDefaultFont", 9),
        anchor="w",
    )
    art_status_lbl.pack(fill="x", pady=(0, 6))

    art_log_box = scrolledtext.ScrolledText(
        art_container,
        height=10,
        font=("TkDefaultFont", 9),
        state="disabled",
    )
    art_log_box.pack(fill="both", expand=True)

    def _get_art_sd_root() -> Path:
        return Path(art_sd_root_var.get())

    def _get_art_root() -> Path:
        return _get_art_sd_root() / "art"

    def _enqueue_art_log(msg: str) -> None:
        with art_ui_lock:
            art_log_queue.append(msg)

    def _write_art_lines(lines: list[str]) -> None:
        if not lines:
            return
        art_log_box.configure(state="normal")
        art_log_box.insert("end", "\n".join(lines) + "\n")
        # Keep log responsive even across huge multi-thousand-ROM batches without truncating the latest batch/recap
        line_count = int(art_log_box.index("end-1c").split(".")[0])
        keep_lines = max(4000, len(lines) + 200)
        if line_count > keep_lines + 1000:
            art_log_box.delete("1.0", f"{line_count - keep_lines}.0")
        art_log_box.see("end")
        art_log_box.configure(state="disabled")

    def _format_stats_banner(stats: ScrapeStats, prefix: str = "") -> str:
        pct = int((stats.processed / stats.total) * 100) if stats.total else 100
        head = f"{prefix} " if prefix else ""
        return (
            f"{head}{stats.processed:,} / {stats.total:,} ({pct}%)  •  "
            f"Found: {stats.found_total:,} (Libretro: {stats.found_libretro:,}, LaunchBox: {stats.found_launchbox:,})  •  "
            f"Cached: {stats.skipped_cached:,}  •  Not Found: {stats.not_found:,}  •  "
            f"Errors: {stats.errors:,}  •  {stats.elapsed_sec:.1f}s"
        )

    def _post_art_ui(fn: Callable[[], None]) -> None:
        with art_ui_lock:
            art_pending_callbacks.append(fn)

    def _drain_art_logs() -> None:
        lines: list[str] = []
        with art_ui_lock:
            while art_log_queue:
                lines.append(art_log_queue.popleft())
        if lines:
            _write_art_lines(lines)

    def _flush_art_ui() -> None:
        nonlocal art_flush_id, art_latest_stats
        art_flush_id = None
        lines: list[str] = []
        callbacks: list[Callable[[], None]] = []
        stats_snap: ScrapeStats | None = None
        with art_ui_lock:
            while art_log_queue:
                lines.append(art_log_queue.popleft())
            if art_latest_stats is not None:
                stats_snap = art_latest_stats
                art_latest_stats = None
            while art_pending_callbacks:
                callbacks.append(art_pending_callbacks.popleft())

        if lines:
            _write_art_lines(lines)
        if stats_snap is not None:
            pct = (stats_snap.processed / stats_snap.total * 100.0) if stats_snap.total else 100.0
            art_progress["value"] = pct
            prefix = "Cancelling..." if art_cancel_event.is_set() else "Scraping:"
            art_status_var.set(_format_stats_banner(stats_snap, prefix=prefix))

        for cb in callbacks:
            cb()

        if art_busy and art_flush_id is None:
            art_flush_id = root.after(60, _flush_art_ui)

    def _sync_folder_controls() -> None:
        if art_busy:
            return
        is_folders = art_scope_var.get() == "folders"
        f_state = "normal" if is_folders else "disabled"
        folder_listbox.configure(
            state=f_state,
            bg=card_bg if is_folders else "#f1f3f6",
            fg=text_dark if is_folders else text_muted,
        )
        for btn in (add_folder_btn, rm_folder_btn, clear_folders_btn):
            btn.configure(state=f_state)
        recursive_cb.configure(state=f_state)

    def _set_art_busy(is_busy: bool, cancellable: bool = False) -> None:
        nonlocal art_busy, art_flush_id
        art_busy = is_busy
        state = "disabled" if is_busy else "normal"
        for w in (
            change_sd_btn,
            scope_sd_rb,
            scope_folders_rb,
            add_folder_btn,
            rm_folder_btn,
            clear_folders_btn,
            recursive_cb,
            sys_all_btn,
            sys_none_btn,
            skip_existing_cb,
            refresh_idx_cb,
            workers_spin,
            scan_roms_btn,
            start_scrape_btn,
        ):
            w.configure(state=state)
        for cb in sys_checkbuttons:
            cb.configure(state=state)
        folder_listbox.configure(state=state)
        cancel_scrape_btn.configure(state="normal" if (is_busy and cancellable) else "disabled")
        if not is_busy:
            _sync_folder_controls()
            if art_flush_id is not None:
                root.after_cancel(art_flush_id)
                art_flush_id = None
            _drain_art_logs()
        elif art_flush_id is None:
            art_flush_id = root.after(60, _flush_art_ui)

    def _on_change_sd_root() -> None:
        if art_busy:
            return
        picked = filedialog.askdirectory(
            title="Select Game Bub SD Card Root Folder",
            initialdir=art_sd_root_var.get(),
        )
        if not picked:
            return
        sd_path = Path(picked).resolve()
        art_sd_root_var.set(str(sd_path))
        art_out_var.set(f"Output: {sd_path / 'art'}  (GemOS GBAR • 140×140 ARGB1555 .raw)")
        _write_art_lines([f"SD Card Root set to: {sd_path}"])

    def _on_add_folder() -> None:
        if art_busy:
            return
        picked = filedialog.askdirectory(
            title="Select ROM Folder to Scrape",
            initialdir=art_sd_root_var.get(),
        )
        if not picked:
            return
        folder = Path(picked).resolve()
        if folder not in selected_folders:
            selected_folders.append(folder)
            folder_listbox.insert("end", str(folder))

    def _on_remove_folder() -> None:
        if art_busy:
            return
        sel = list(folder_listbox.curselection())
        for idx in reversed(sel):
            folder_listbox.delete(idx)
            del selected_folders[idx]

    def _on_clear_folders() -> None:
        if art_busy:
            return
        selected_folders.clear()
        folder_listbox.delete(0, "end")

    def _on_clear_art_log() -> None:
        art_log_box.configure(state="normal")
        art_log_box.delete("1.0", "end")
        art_log_box.configure(state="disabled")

    def _collect_art_inputs() -> tuple[list[Path], set[str], bool, int] | None:
        allowed = {k for k, v in art_sys_vars.items() if v.get()}
        if not allowed:
            messagebox.showinfo("No Systems Selected", "Select at least one system to scan.")
            return None

        if art_scope_var.get() == "sd":
            sd_root = _get_art_sd_root()
            if not sd_root.is_dir():
                messagebox.showwarning("SD Root Missing", f"SD card folder does not exist:\n{sd_root}")
                return None
            targets = [sd_root]
            recursive = True
        else:
            if not selected_folders:
                messagebox.showinfo(
                    "No Folders Selected",
                    "Click 'Add Folder...' to choose one or more ROM folders, or switch to 'Entire SD Card'.",
                )
                return None
            missing = [str(p) for p in selected_folders if not p.exists()]
            if missing:
                messagebox.showwarning("Folder Not Found", "These folder(s) no longer exist:\n" + "\n".join(missing))
                return None
            targets = list(selected_folders)
            recursive = art_recursive_var.get()

        try:
            workers = max(1, min(16, int(art_workers_var.get())))
        except ValueError:
            workers = 8
        art_workers_var.set(str(workers))
        return targets, allowed, recursive, workers

    def _on_scan_roms() -> None:
        if art_busy:
            return
        cfg = _collect_art_inputs()
        if cfg is None:
            return
        targets, allowed, recursive, _workers = cfg
        art_root = _get_art_root()
        overwrite = not art_skip_existing_var.get()

        _set_art_busy(True, cancellable=False)
        art_progress["value"] = 0
        art_status_var.set("Scanning for supported ROMs...")
        _enqueue_art_log(f"Scanning {len(targets)} target(s)...")

        def _worker() -> None:
            try:
                jobs = scan_roms_for_boxart(
                    targets,
                    art_root=art_root,
                    allowed_systems=allowed,
                    recursive=recursive,
                )
                by_sys: dict[str, list[int]] = {}
                cached = 0
                for j in jobs:
                    entry = by_sys.setdefault(j.system.label, [0, 0])
                    entry[0] += 1
                    if j.already_cached:
                        entry[1] += 1
                        cached += 1
                to_scrape = len(jobs) if overwrite else (len(jobs) - cached)

                def _done() -> None:
                    if not jobs:
                        art_status_var.set("Scan complete: no supported ROMs found.")
                        _enqueue_art_log("Scan found 0 supported ROM files.")
                    else:
                        summary = ", ".join(
                            f"{label}: {tot} ({tot - c} missing)"
                            for label, (tot, c) in sorted(by_sys.items())
                        )
                        art_status_var.set(
                            f"Scan complete: {len(jobs):,} ROM(s) found — {cached:,} cached, {to_scrape:,} to scrape."
                        )
                        _enqueue_art_log(f"Found {len(jobs):,} ROM(s): {summary}")
                        _enqueue_art_log(f"Art destination: {art_root}")
                    _set_art_busy(False)

                _post_art_ui(_done)
            except Exception as exc:
                def _err() -> None:
                    art_status_var.set(f"Scan error: {exc}")
                    _enqueue_art_log(f"[ERR] Scan failed: {exc}")
                    _set_art_busy(False)

                _post_art_ui(_err)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_start_scrape() -> None:
        if art_busy:
            return
        if not has_pillow():
            messagebox.showerror(
                "Pillow Required",
                "Box art scraping requires Pillow to decode and resize images to GemOS GBAR format.\n\n"
                "Install it with:\n  pip install pillow\n\n"
                "(Or use the prebuilt GemOSUpdater.exe release, which bundles Pillow automatically.)",
            )
            return

        cfg = _collect_art_inputs()
        if cfg is None:
            return
        targets, allowed, recursive, workers = cfg
        art_root = _get_art_root()
        overwrite = not art_skip_existing_var.get()
        refresh_idx = art_refresh_idx_var.get()

        art_cancel_event.clear()
        _set_art_busy(True, cancellable=True)
        art_progress["value"] = 0
        art_status_var.set("Scanning ROMs...")
        _enqueue_art_log(
            f"Starting GemOS box art scrape -> {art_root} (workers={workers}, "
            f"{'overwrite existing' if overwrite else 'skip existing'})..."
        )

        def _worker() -> None:
            nonlocal art_latest_stats
            try:
                jobs = scan_roms_for_boxart(
                    targets,
                    art_root=art_root,
                    allowed_systems=allowed,
                    recursive=recursive,
                )
                if not jobs:
                    def _none() -> None:
                        art_progress["value"] = 0
                        art_status_var.set("No supported ROMs found in the selected target(s).")
                        _enqueue_art_log("No supported ROMs found.")
                        _set_art_busy(False)

                    _post_art_ui(_none)
                    return

                cached_cnt = sum(1 for j in jobs if j.already_cached)
                need_cnt = len(jobs) if overwrite else (len(jobs) - cached_cnt)
                _enqueue_art_log(
                    f"Queued {len(jobs):,} ROM(s) ({cached_cnt:,} already cached, {need_cnt:,} to scrape)."
                )

                engine = BoxArtScraperEngine(art_root=art_root, refresh_indexes=refresh_idx)

                def _on_progress(stats: ScrapeStats, job: RomArtJob | None, outcome: str, detail: str) -> None:
                    nonlocal art_latest_stats
                    with art_ui_lock:
                        art_latest_stats = stats
                        if job is not None:
                            if outcome == "found_libretro":
                                art_log_queue.append(f"[OK] [{job.system.label}] {job.rom_stem} -> {detail}")
                            elif outcome == "found_launchbox":
                                art_log_queue.append(f"[LB] [{job.system.label}] {job.rom_stem} -> {detail}")
                            elif outcome == "not_found":
                                art_log_queue.append(f"[--] [{job.system.label}] {job.rom_stem} (no match)")
                            elif outcome == "error":
                                art_log_queue.append(f"[ERR] [{job.system.label}] {job.rom_stem}: {detail}")

                final_stats = engine.scrape_batch(
                    jobs,
                    overwrite=overwrite,
                    max_workers=workers,
                    cancel_event=art_cancel_event,
                    log_fn=_enqueue_art_log,
                    progress_fn=_on_progress,
                )

                def _done() -> None:
                    nonlocal art_latest_stats
                    with art_ui_lock:
                        art_latest_stats = None
                    prefix = "Cancelled:" if final_stats.cancelled else "Done:"
                    banner = _format_stats_banner(final_stats, prefix=prefix)
                    _enqueue_art_log(banner)
                    for recap_line in format_scrape_recap(final_stats):
                        _enqueue_art_log(recap_line)
                    _set_art_busy(False)
                    art_progress["value"] = (
                        (final_stats.processed / final_stats.total * 100.0)
                        if final_stats.total
                        else 100.0
                    )
                    art_status_var.set(banner)

                _post_art_ui(_done)
            except Exception as exc:
                def _err() -> None:
                    nonlocal art_latest_stats
                    with art_ui_lock:
                        art_latest_stats = None
                    _enqueue_art_log(f"[ERR] Scrape failed: {exc}")
                    _set_art_busy(False)
                    art_status_var.set(f"Scrape failed: {exc}")

                _post_art_ui(_err)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_cancel_scrape() -> None:
        if not art_busy:
            return
        art_cancel_event.set()
        cancel_scrape_btn.configure(state="disabled")
        art_status_var.set("Cancelling scrape — waiting for active downloads to finish...")
        _enqueue_art_log("[!] Cancel requested...")

    change_sd_btn.configure(command=_on_change_sd_root)
    scope_sd_rb.configure(command=_sync_folder_controls)
    scope_folders_rb.configure(command=_sync_folder_controls)
    add_folder_btn.configure(command=_on_add_folder)
    rm_folder_btn.configure(command=_on_remove_folder)
    clear_folders_btn.configure(command=_on_clear_folders)
    sys_all_btn.configure(command=lambda: [v.set(True) for v in art_sys_vars.values()])
    sys_none_btn.configure(command=lambda: [v.set(False) for v in art_sys_vars.values()])
    scan_roms_btn.configure(command=_on_scan_roms)
    start_scrape_btn.configure(command=_on_start_scrape)
    cancel_scrape_btn.configure(command=_on_cancel_scrape)
    clear_art_log_btn.configure(command=_on_clear_art_log)

    _sync_folder_controls()
    if not has_pillow():
        _write_art_lines([
            "[!] Pillow is not installed in this Python environment.",
            "    Install it with `pip install pillow` to enable GemOS RAW box art scraping.",
        ])

    # =========================================================================
    # TAB 3: GemOS Cheat Cache
    # =========================================================================
    cheat_busy = False
    cheat_cancel_event = threading.Event()
    cheat_ui_lock = threading.Lock()
    cheat_log_queue: deque[str] = deque()
    cheat_pending_callbacks: deque[Callable[[], None]] = deque()
    cheat_latest_stats: CheatBatchStats | None = None
    cheat_flush_id: str | None = None
    cheat_selected_folders: list[Path] = []
    cheat_pending_ambiguous: list[AmbiguousCheatItem] = []
    cheat_last_stats: CheatBatchStats | None = None
    cheat_last_engine: CheatCacheEngine | None = None

    cheat_sd_root_var = tk.StringVar(value=str(SCRIPT_DIR))
    cheat_out_var = tk.StringVar(
        value=f"Output: {CHEATS_DIR}  (GemOS / Libretro .cht • No-Intro CRC32 matched)"
    )
    cheat_scope_var = tk.StringVar(value="sd")
    cheat_recursive_var = tk.BooleanVar(value=True)
    cheat_skip_existing_var = tk.BooleanVar(value=True)
    cheat_refresh_idx_var = tk.BooleanVar(value=False)
    cheat_snes_wram_var = tk.BooleanVar(value=True)
    cheat_workers_var = tk.StringVar(value="8")
    cheat_status_var = tk.StringVar(
        value="Ready — cache GemOS .cht cheats for the entire SD card or selected ROM folders."
    )
    cheat_sys_vars: dict[str, tk.BooleanVar] = {
        s.key: tk.BooleanVar(value=True) for s in CHEAT_SYSTEMS
    }

    cheat_container = tk.Frame(cheat_tab, bg=bg_main, padx=12, pady=10)
    cheat_container.pack(fill="both", expand=True)

    # Card 1: SD Card Root & Output Format
    cheat_sd_card = tk.Frame(
        cheat_container,
        bg=card_bg,
        highlightbackground=card_border,
        highlightthickness=1,
        padx=12,
        pady=10,
    )
    cheat_sd_card.pack(fill="x", pady=(0, 8))

    cheat_sd_row = tk.Frame(cheat_sd_card, bg=card_bg)
    cheat_sd_row.pack(fill="x")

    tk.Label(
        cheat_sd_row,
        text="SD Card Root:",
        bg=card_bg,
        fg=text_dark,
        font=("TkDefaultFont", 10, "bold"),
    ).pack(side="left")

    tk.Label(
        cheat_sd_row,
        textvariable=cheat_sd_root_var,
        bg=card_bg,
        fg=text_dark,
        font=("TkDefaultFont", 9),
        anchor="w",
    ).pack(side="left", padx=(8, 8), fill="x", expand=True)

    cheat_change_sd_btn = ttk.Button(cheat_sd_row, text="Change SD Root...")
    cheat_change_sd_btn.pack(side="right")

    tk.Label(
        cheat_sd_card,
        textvariable=cheat_out_var,
        bg=card_bg,
        fg=text_muted,
        font=("TkDefaultFont", 9),
        anchor="w",
    ).pack(fill="x", pady=(4, 0))

    # Card 2: Scope, Folder Picker, Systems & GemOS Cheat Options
    cheat_cfg_card = tk.Frame(
        cheat_container,
        bg=card_bg,
        highlightbackground=card_border,
        highlightthickness=1,
        padx=12,
        pady=10,
    )
    cheat_cfg_card.pack(fill="x", pady=(0, 8))

    cheat_scope_row = tk.Frame(cheat_cfg_card, bg=card_bg)
    cheat_scope_row.pack(fill="x", pady=(0, 6))

    tk.Label(
        cheat_scope_row,
        text="Cache Target:",
        bg=card_bg,
        fg=text_dark,
        font=("TkDefaultFont", 10, "bold"),
    ).pack(side="left", padx=(0, 10))

    cheat_scope_sd_rb = ttk.Radiobutton(
        cheat_scope_row,
        text="Entire SD Card (all supported ROM folders)",
        value="sd",
        variable=cheat_scope_var,
    )
    cheat_scope_sd_rb.pack(side="left", padx=(0, 14))

    cheat_scope_folders_rb = ttk.Radiobutton(
        cheat_scope_row,
        text="Selected Folders",
        value="folders",
        variable=cheat_scope_var,
    )
    cheat_scope_folders_rb.pack(side="left")

    cheat_folder_section = tk.Frame(cheat_cfg_card, bg=card_bg)
    cheat_folder_section.pack(fill="x", pady=(2, 8))

    cheat_folder_wrap = tk.Frame(cheat_folder_section, bg=card_bg)
    cheat_folder_wrap.pack(side="left", fill="both", expand=True)

    cheat_folder_listbox = tk.Listbox(
        cheat_folder_wrap,
        height=4,
        selectmode="extended",
        font=("TkDefaultFont", 9),
        activestyle="none",
        highlightthickness=1,
        highlightbackground=card_border,
        relief="flat",
    )
    cheat_folder_sb = ttk.Scrollbar(cheat_folder_wrap, orient="vertical", command=cheat_folder_listbox.yview)
    cheat_folder_listbox.configure(yscrollcommand=cheat_folder_sb.set)
    cheat_folder_listbox.pack(side="left", fill="both", expand=True)
    cheat_folder_sb.pack(side="right", fill="y")

    cheat_folder_btn_col = tk.Frame(cheat_folder_section, bg=card_bg, padx=8)
    cheat_folder_btn_col.pack(side="right", fill="y")

    cheat_add_folder_btn = ttk.Button(cheat_folder_btn_col, text="Add Folder...", width=15)
    cheat_add_folder_btn.pack(fill="x", pady=(0, 4))

    cheat_rm_folder_btn = ttk.Button(cheat_folder_btn_col, text="Remove Selected", width=15)
    cheat_rm_folder_btn.pack(fill="x", pady=(0, 4))

    cheat_clear_folders_btn = ttk.Button(cheat_folder_btn_col, text="Clear List", width=15)
    cheat_clear_folders_btn.pack(fill="x", pady=(0, 4))

    cheat_recursive_cb = tk.Checkbutton(
        cheat_folder_btn_col,
        text="Include subfolders",
        variable=cheat_recursive_var,
        bg=card_bg,
        activebackground=card_bg,
        fg=text_dark,
        font=("TkDefaultFont", 9),
    )
    cheat_recursive_cb.pack(anchor="w")

    # Supported Systems checkboxes (6 GemOS cheat-capable systems)
    cheat_sys_row = tk.Frame(cheat_cfg_card, bg=card_bg)
    cheat_sys_row.pack(fill="x", pady=(2, 6))

    tk.Label(
        cheat_sys_row,
        text="Systems:",
        bg=card_bg,
        fg=text_dark,
        font=("TkDefaultFont", 10, "bold"),
    ).pack(side="left", padx=(0, 8))

    cheat_sys_checkbuttons: list[tk.Checkbutton] = []
    for sys_info in CHEAT_SYSTEMS:
        cb = tk.Checkbutton(
            cheat_sys_row,
            text=sys_info.label,
            variable=cheat_sys_vars[sys_info.key],
            bg=card_bg,
            activebackground=card_bg,
            fg=text_dark,
            font=("TkDefaultFont", 9),
        )
        cb.pack(side="left", padx=(0, 6))
        cheat_sys_checkbuttons.append(cb)

    cheat_sys_none_btn = ttk.Button(cheat_sys_row, text="None", width=6)
    cheat_sys_none_btn.pack(side="right", padx=(4, 0))
    cheat_sys_all_btn = ttk.Button(cheat_sys_row, text="All", width=5)
    cheat_sys_all_btn.pack(side="right")

    # Options row 1
    cheat_opt_row1 = tk.Frame(cheat_cfg_card, bg=card_bg)
    cheat_opt_row1.pack(fill="x", pady=(0, 2))

    cheat_skip_cb = tk.Checkbutton(
        cheat_opt_row1,
        text="Skip ROMs that already have .cht cheats",
        variable=cheat_skip_existing_var,
        bg=card_bg,
        activebackground=card_bg,
        fg=text_dark,
        font=("TkDefaultFont", 9),
    )
    cheat_skip_cb.pack(side="left", padx=(0, 14))

    cheat_refresh_cb = tk.Checkbutton(
        cheat_opt_row1,
        text="Refresh cached DAT & catalog indexes",
        variable=cheat_refresh_idx_var,
        bg=card_bg,
        activebackground=card_bg,
        fg=text_dark,
        font=("TkDefaultFont", 9),
    )
    cheat_refresh_cb.pack(side="left", padx=(0, 14))

    cheat_workers_spin = ttk.Spinbox(cheat_opt_row1, from_=1, to=16, width=4, textvariable=cheat_workers_var)
    cheat_workers_spin.pack(side="right")
    tk.Label(
        cheat_opt_row1,
        text="Parallel Workers:",
        bg=card_bg,
        fg=text_dark,
        font=("TkDefaultFont", 9),
    ).pack(side="right", padx=(0, 6))

    # Options row 2 (GemOS SNES cheat format option)
    cheat_opt_row2 = tk.Frame(cheat_cfg_card, bg=card_bg)
    cheat_opt_row2.pack(fill="x")

    cheat_snes_wram_cb = tk.Checkbutton(
        cheat_opt_row2,
        text="Prefer SNES WRAM / full cheat sets (jeremy.SNES — uncheck to prefer Game Genie only)",
        variable=cheat_snes_wram_var,
        bg=card_bg,
        activebackground=card_bg,
        fg=text_dark,
        font=("TkDefaultFont", 9),
    )
    cheat_snes_wram_cb.pack(side="left")

    # Action buttons + progress + log
    cheat_action_row = tk.Frame(cheat_container, bg=bg_main)
    cheat_action_row.pack(fill="x", pady=(0, 6))

    cheat_scan_btn = ttk.Button(cheat_action_row, text="Scan ROMs")
    cheat_scan_btn.pack(side="left", padx=(0, 8))

    cheat_start_btn = ttk.Button(cheat_action_row, text="Start Caching")
    cheat_start_btn.pack(side="left", padx=(0, 8))

    cheat_cancel_btn = ttk.Button(cheat_action_row, text="Cancel", state="disabled")
    cheat_cancel_btn.pack(side="left", padx=(0, 8))

    cheat_review_btn = ttk.Button(cheat_action_row, text="Review Ambiguous (0)", state="disabled")
    cheat_review_btn.pack(side="left", padx=(0, 8))

    cheat_clear_log_btn = ttk.Button(cheat_action_row, text="Clear Log")
    cheat_clear_log_btn.pack(side="right")

    cheat_progress = ttk.Progressbar(cheat_container, orient="horizontal", mode="determinate", maximum=100)
    cheat_progress.pack(fill="x", pady=(0, 4))

    tk.Label(
        cheat_container,
        textvariable=cheat_status_var,
        bg=bg_main,
        fg=text_dark,
        font=("TkDefaultFont", 9),
        anchor="w",
    ).pack(fill="x", pady=(0, 6))

    cheat_log_box = scrolledtext.ScrolledText(
        cheat_container,
        height=9,
        font=("TkDefaultFont", 9),
        state="disabled",
    )
    cheat_log_box.pack(fill="both", expand=True)

    def _get_cheat_sd_root() -> Path:
        return Path(cheat_sd_root_var.get())

    def _get_cheats_root() -> Path:
        return _get_cheat_sd_root() / "cheats"

    def _enqueue_cheat_log(msg: str) -> None:
        with cheat_ui_lock:
            cheat_log_queue.append(msg)

    def _write_cheat_lines(lines: list[str]) -> None:
        if not lines:
            return
        cheat_log_box.configure(state="normal")
        cheat_log_box.insert("end", "\n".join(lines) + "\n")
        line_count = int(cheat_log_box.index("end-1c").split(".")[0])
        keep_lines = max(4000, len(lines) + 200)
        if line_count > keep_lines + 1000:
            cheat_log_box.delete("1.0", f"{line_count - keep_lines}.0")
        cheat_log_box.see("end")
        cheat_log_box.configure(state="disabled")

    def _format_cheat_banner(stats: CheatBatchStats, prefix: str = "") -> str:
        pct = int((stats.processed / stats.total) * 100) if stats.total else 100
        head = f"{prefix} " if prefix else ""
        return (
            f"{head}{stats.processed:,} / {stats.total:,} ({pct}%)  •  "
            f"Cached: {stats.downloaded:,} (CRC: {stats.crc_matched:,})  •  "
            f"Existing: {stats.skipped_cached:,}  •  Needs Review: {stats.ambiguous:,}  •  "
            f"Not Found: {stats.not_found:,}  •  Errors: {stats.errors:,}  •  {stats.elapsed_sec:.1f}s"
        )

    def _update_review_btn() -> None:
        cnt = len(cheat_pending_ambiguous)
        cheat_review_btn.configure(
            text=f"Review Ambiguous ({cnt})",
            state="normal" if (cnt > 0 and not cheat_busy) else "disabled",
        )

    def _post_cheat_ui(fn: Callable[[], None]) -> None:
        with cheat_ui_lock:
            cheat_pending_callbacks.append(fn)

    def _drain_cheat_logs() -> None:
        lines: list[str] = []
        with cheat_ui_lock:
            while cheat_log_queue:
                lines.append(cheat_log_queue.popleft())
        if lines:
            _write_cheat_lines(lines)

    def _flush_cheat_ui() -> None:
        nonlocal cheat_flush_id, cheat_latest_stats
        cheat_flush_id = None
        lines: list[str] = []
        callbacks: list[Callable[[], None]] = []
        stats_snap: CheatBatchStats | None = None
        with cheat_ui_lock:
            while cheat_log_queue:
                lines.append(cheat_log_queue.popleft())
            if cheat_latest_stats is not None:
                stats_snap = cheat_latest_stats
                cheat_latest_stats = None
            while cheat_pending_callbacks:
                callbacks.append(cheat_pending_callbacks.popleft())

        if lines:
            _write_cheat_lines(lines)
        if stats_snap is not None:
            pct = (stats_snap.processed / stats_snap.total * 100.0) if stats_snap.total else 100.0
            cheat_progress["value"] = pct
            prefix = "Cancelling..." if cheat_cancel_event.is_set() else "Caching:"
            cheat_status_var.set(_format_cheat_banner(stats_snap, prefix=prefix))

        for cb in callbacks:
            cb()

        if cheat_busy and cheat_flush_id is None:
            cheat_flush_id = root.after(60, _flush_cheat_ui)

    def _sync_cheat_folder_controls() -> None:
        if cheat_busy:
            return
        is_folders = cheat_scope_var.get() == "folders"
        f_state = "normal" if is_folders else "disabled"
        cheat_folder_listbox.configure(
            state=f_state,
            bg=card_bg if is_folders else "#f1f3f6",
            fg=text_dark if is_folders else text_muted,
        )
        for btn in (cheat_add_folder_btn, cheat_rm_folder_btn, cheat_clear_folders_btn):
            btn.configure(state=f_state)
        cheat_recursive_cb.configure(state=f_state)

    def _set_cheat_busy(is_busy: bool, cancellable: bool = False) -> None:
        nonlocal cheat_busy, cheat_flush_id
        cheat_busy = is_busy
        state = "disabled" if is_busy else "normal"
        for w in (
            cheat_change_sd_btn,
            cheat_scope_sd_rb,
            cheat_scope_folders_rb,
            cheat_add_folder_btn,
            cheat_rm_folder_btn,
            cheat_clear_folders_btn,
            cheat_recursive_cb,
            cheat_sys_all_btn,
            cheat_sys_none_btn,
            cheat_skip_cb,
            cheat_refresh_cb,
            cheat_snes_wram_cb,
            cheat_workers_spin,
            cheat_scan_btn,
            cheat_start_btn,
        ):
            w.configure(state=state)
        for cb in cheat_sys_checkbuttons:
            cb.configure(state=state)
        cheat_folder_listbox.configure(state=state)
        cheat_cancel_btn.configure(state="normal" if (is_busy and cancellable) else "disabled")
        _update_review_btn()
        if not is_busy:
            _sync_cheat_folder_controls()
            if cheat_flush_id is not None:
                root.after_cancel(cheat_flush_id)
                cheat_flush_id = None
            _drain_cheat_logs()
        elif cheat_flush_id is None:
            cheat_flush_id = root.after(60, _flush_cheat_ui)

    def _on_cheat_change_sd() -> None:
        if cheat_busy:
            return
        picked = filedialog.askdirectory(
            title="Select Game Bub SD Card Root Folder",
            initialdir=cheat_sd_root_var.get(),
        )
        if not picked:
            return
        sd_path = Path(picked).resolve()
        cheat_sd_root_var.set(str(sd_path))
        cheat_out_var.set(
            f"Output: {sd_path / 'cheats'}  (GemOS / Libretro .cht • No-Intro CRC32 matched)"
        )
        _write_cheat_lines([f"SD Card Root set to: {sd_path}"])

    def _on_cheat_add_folder() -> None:
        if cheat_busy:
            return
        picked = filedialog.askdirectory(
            title="Select ROM Folder to Cache Cheats For",
            initialdir=cheat_sd_root_var.get(),
        )
        if not picked:
            return
        folder = Path(picked).resolve()
        if folder not in cheat_selected_folders:
            cheat_selected_folders.append(folder)
            cheat_folder_listbox.insert("end", str(folder))

    def _on_cheat_rm_folder() -> None:
        if cheat_busy:
            return
        sel = list(cheat_folder_listbox.curselection())
        for idx in reversed(sel):
            cheat_folder_listbox.delete(idx)
            del cheat_selected_folders[idx]

    def _on_cheat_clear_folders() -> None:
        if cheat_busy:
            return
        cheat_selected_folders.clear()
        cheat_folder_listbox.delete(0, "end")

    def _on_clear_cheat_log() -> None:
        cheat_log_box.configure(state="normal")
        cheat_log_box.delete("1.0", "end")
        cheat_log_box.configure(state="disabled")

    def _collect_cheat_inputs() -> tuple[list[Path], set[str], bool, int] | None:
        allowed = {k for k, v in cheat_sys_vars.items() if v.get()}
        if not allowed:
            messagebox.showinfo("No Systems Selected", "Select at least one system to scan.")
            return None

        if cheat_scope_var.get() == "sd":
            sd_root = _get_cheat_sd_root()
            if not sd_root.is_dir():
                messagebox.showwarning("SD Root Missing", f"SD card folder does not exist:\n{sd_root}")
                return None
            targets = [sd_root]
            recursive = True
        else:
            if not cheat_selected_folders:
                messagebox.showinfo(
                    "No Folders Selected",
                    "Click 'Add Folder...' to choose one or more ROM folders, or switch to 'Entire SD Card'.",
                )
                return None
            missing = [str(p) for p in cheat_selected_folders if not p.exists()]
            if missing:
                messagebox.showwarning("Folder Not Found", "These folder(s) no longer exist:\n" + "\n".join(missing))
                return None
            targets = list(cheat_selected_folders)
            recursive = cheat_recursive_var.get()

        try:
            workers = max(1, min(16, int(cheat_workers_var.get())))
        except ValueError:
            workers = 8
        cheat_workers_var.set(str(workers))
        return targets, allowed, recursive, workers

    def _open_cheat_review_dialog() -> None:
        """Prompts the user at the end of a batch to pick the right revision/version for hash-unresolved ROMs."""
        nonlocal cheat_pending_ambiguous
        if cheat_busy or not cheat_pending_ambiguous:
            return

        engine = cheat_last_engine or CheatCacheEngine(cheats_root=_get_cheats_root())
        prefer_snes_wram = cheat_snes_wram_var.get()
        queue_items = list(cheat_pending_ambiguous)
        total_items = len(queue_items)
        cur_idx = 0
        skipped_items: list[AmbiguousCheatItem] = []
        displayed_cands: list[tuple[str, CheatSystem | None]] = []
        dl_busy = False

        dlg = tk.Toplevel(root)
        dlg.title("Select Matching Cheat Version")
        dlg.geometry("740x520")
        dlg.minsize(600, 420)
        dlg.configure(bg=bg_main)
        dlg.transient(root)
        dlg.grab_set()

        hdr_var = tk.StringVar()
        rom_var = tk.StringVar()
        hash_var = tk.StringVar()
        dest_var = tk.StringVar()
        search_q_var = tk.StringVar()
        dlg_status_var = tk.StringVar()

        dlg_body = tk.Frame(dlg, bg=bg_main, padx=14, pady=12)
        dlg_body.pack(fill="both", expand=True)

        tk.Label(
            dlg_body,
            textvariable=hdr_var,
            font=(title_font_family, 13, "bold"),
            bg=bg_main,
            fg=text_dark,
            anchor="w",
        ).pack(fill="x", pady=(0, 6))

        info_card = tk.Frame(
            dlg_body,
            bg=card_bg,
            highlightbackground=card_border,
            highlightthickness=1,
            padx=10,
            pady=8,
        )
        info_card.pack(fill="x", pady=(0, 8))

        tk.Label(
            info_card,
            textvariable=rom_var,
            font=("TkDefaultFont", 10, "bold"),
            bg=card_bg,
            fg=text_dark,
            anchor="w",
        ).pack(fill="x")
        tk.Label(
            info_card,
            textvariable=hash_var,
            font=("TkDefaultFont", 9),
            bg=card_bg,
            fg=accent_amber,
            anchor="w",
        ).pack(fill="x", pady=(2, 0))
        tk.Label(
            info_card,
            textvariable=dest_var,
            font=("TkDefaultFont", 8),
            bg=card_bg,
            fg=text_muted,
            anchor="w",
        ).pack(fill="x", pady=(2, 0))

        search_row = tk.Frame(dlg_body, bg=bg_main)
        search_row.pack(fill="x", pady=(0, 6))

        tk.Label(search_row, text="Manual Search:", bg=bg_main, fg=text_dark, font=("TkDefaultFont", 9)).pack(side="left")
        dlg_search_entry = ttk.Entry(search_row, textvariable=search_q_var)
        dlg_search_entry.pack(side="left", fill="x", expand=True, padx=(6, 6))
        dlg_search_btn = ttk.Button(search_row, text="Search Catalog")
        dlg_search_btn.pack(side="left", padx=(0, 6))
        dlg_reset_btn = ttk.Button(search_row, text="Reset Matches")
        dlg_reset_btn.pack(side="left")

        cand_frame = tk.Frame(dlg_body, bg=card_bg, highlightbackground=card_border, highlightthickness=1)
        cand_frame.pack(fill="both", expand=True, pady=(0, 6))

        cand_lb = tk.Listbox(
            cand_frame,
            selectmode="browse",
            font=("TkDefaultFont", 10),
            activestyle="none",
            relief="flat",
            highlightthickness=0,
            bg=card_bg,
            fg=text_dark,
            selectbackground=accent_blue,
            selectforeground="#ffffff",
        )
        cand_sb = ttk.Scrollbar(cand_frame, orient="vertical", command=cand_lb.yview)
        cand_lb.configure(yscrollcommand=cand_sb.set)
        cand_lb.pack(side="left", fill="both", expand=True)
        cand_sb.pack(side="right", fill="y")

        tk.Label(
            dlg_body,
            textvariable=dlg_status_var,
            bg=bg_main,
            fg=text_muted,
            font=("TkDefaultFont", 9),
            anchor="w",
        ).pack(fill="x", pady=(0, 8))

        btn_bar = tk.Frame(dlg_body, bg=bg_main)
        btn_bar.pack(fill="x")

        dl_btn = ttk.Button(btn_bar, text="Download Selected")
        dl_btn.pack(side="left", padx=(0, 8))

        skip_btn = ttk.Button(btn_bar, text="Skip This ROM")
        skip_btn.pack(side="left", padx=(0, 8))

        skip_all_btn = ttk.Button(btn_bar, text="Skip Remaining")
        skip_all_btn.pack(side="right")

        def _set_dlg_busy(is_b: bool) -> None:
            nonlocal dl_busy
            dl_busy = is_b
            st = "disabled" if is_b else "normal"
            for w in (dl_btn, skip_btn, skip_all_btn, dlg_search_btn, dlg_reset_btn, dlg_search_entry):
                w.configure(state=st)

        def _populate_candidates(cands: list[CheatCandidate], cat_sys: CheatSystem | None) -> None:
            displayed_cands.clear()
            cand_lb.delete(0, "end")
            for ci, cand in enumerate(cands):
                displayed_cands.append((cand.name, cat_sys))
                prefix = "[Recommended]  " if ci == 0 else "               "
                cand_lb.insert("end", f"{prefix}{cand.name}")
            if displayed_cands:
                cand_lb.selection_set(0)
                cand_lb.activate(0)
                cand_lb.see(0)

        def _finish_dialog() -> None:
            nonlocal cheat_pending_ambiguous
            remaining = skipped_items + queue_items[cur_idx:]
            cheat_pending_ambiguous = remaining
            engine.fetcher.close_all()
            if cheat_last_stats is not None:
                cheat_last_stats.ambiguous = len(remaining)
                cheat_last_stats.ambiguous_items = list(remaining)
                banner = _format_cheat_banner(cheat_last_stats, prefix="Done:")
                cheat_status_var.set(banner)
                recap = format_cheat_recap(cheat_last_stats, unresolved_ambiguous=remaining)
                if recap:
                    _write_cheat_lines(recap)
                else:
                    _write_cheat_lines(["All pending cheat selections resolved!"])
            _update_review_btn()
            dlg.destroy()

        def _load_current() -> None:
            if cur_idx >= total_items:
                _finish_dialog()
                return
            item = queue_items[cur_idx]
            sr = item.search_result
            hdr_var.set(f"Multiple Candidate Versions — Pick Match ({cur_idx + 1} of {total_items})")
            rom_var.set(f"[{item.job.system.label}]  {item.job.rom_stem}")
            crc_str = f"CRC32 {sr.crc32_hex}" if sr.crc32_hex else "CRC32 unavailable"
            if sr.crc_matched and sr.identified_name:
                hash_var.set(
                    f"{crc_str} matched No-Intro '{sr.identified_name}', but no exact .cht filename matched."
                )
            else:
                hash_var.set(
                    f"{crc_str} not found in No-Intro DAT — please select the revision/region that matches your ROM."
                )
            dest_var.set(f"Save path: {item.job.cheat_path}")
            search_q_var.set(_strip_rom_tags(item.job.rom_stem))
            _populate_candidates(sr.candidates, sr.catalog_sys)
            dlg_status_var.set(
                f"{len(sr.candidates)} candidate(s) found. Double-click or click 'Download Selected', or skip."
            )

        def _on_manual_search(_event=None) -> None:
            if dl_busy or cur_idx >= total_items:
                return
            item = queue_items[cur_idx]
            q = search_q_var.get().strip()
            sr_manual = engine.search_catalog_by_query(
                item.job.system,
                q,
                prefer_snes_wram=prefer_snes_wram,
                log_fn=lambda _m: None,
            )
            if sr_manual.candidates:
                _populate_candidates(sr_manual.candidates, sr_manual.catalog_sys)
                dlg_status_var.set(f"Manual search for '{q}' returned {len(sr_manual.candidates)} candidate(s).")
            else:
                _populate_candidates([], None)
                dlg_status_var.set(f"No catalog matches for '{q}'. Try a shorter title or click 'Reset Matches'.")

        def _on_reset_matches() -> None:
            if dl_busy or cur_idx >= total_items:
                return
            item = queue_items[cur_idx]
            _populate_candidates(item.search_result.candidates, item.search_result.catalog_sys)
            dlg_status_var.set(f"Restored {len(item.search_result.candidates)} automatic candidate(s).")

        def _on_download_selected(_event=None) -> None:
            nonlocal cur_idx
            if dl_busy or cur_idx >= total_items:
                return
            sel = cand_lb.curselection()
            if not sel:
                dlg_status_var.set("Select a candidate from the list first.")
                return
            cand_name, cat_sys = displayed_cands[sel[0]]
            item = queue_items[cur_idx]
            _set_dlg_busy(True)
            dlg_status_var.set(f"Downloading '{cand_name}'...")

            result_box: dict[str, Any] = {}

            def _dl_worker() -> None:
                ok, cnt, detail = engine.download_candidate(item.job, cand_name, catalog_sys=cat_sys)
                result_box["done"] = (ok, cnt, detail)

            def _poll_dl() -> None:
                if "done" not in result_box:
                    if dlg.winfo_exists():
                        dlg.after(40, _poll_dl)
                    return
                ok, _cnt, detail = result_box["done"]
                _set_dlg_busy(False)
                if ok:
                    if cheat_last_stats is not None:
                        cheat_last_stats.downloaded += 1
                    _write_cheat_lines([f"[PICK] [{item.job.system.label}] {item.job.rom_stem} -> {detail}"])
                    nonlocal cur_idx
                    cur_idx += 1
                    _load_current()
                else:
                    dlg_status_var.set(f"Download failed: {detail} — try another candidate or Skip.")
                    _write_cheat_lines([f"[ERR] [{item.job.system.label}] {item.job.rom_stem}: {detail}"])

            threading.Thread(target=_dl_worker, daemon=True).start()
            dlg.after(40, _poll_dl)

        def _on_skip_one() -> None:
            nonlocal cur_idx
            if dl_busy or cur_idx >= total_items:
                return
            item = queue_items[cur_idx]
            skipped_items.append(item)
            _write_cheat_lines([f"[SKIP] [{item.job.system.label}] {item.job.rom_stem} (skipped during review)"])
            cur_idx += 1
            _load_current()

        def _on_skip_all() -> None:
            if dl_busy:
                return
            _finish_dialog()

        dl_btn.configure(command=_on_download_selected)
        skip_btn.configure(command=_on_skip_one)
        skip_all_btn.configure(command=_on_skip_all)
        dlg_search_btn.configure(command=_on_manual_search)
        dlg_reset_btn.configure(command=_on_reset_matches)
        dlg_search_entry.bind("<Return>", _on_manual_search)
        cand_lb.bind("<Double-Button-1>", _on_download_selected)
        dlg.protocol("WM_DELETE_WINDOW", _on_skip_all)

        _load_current()

    def _on_cheat_scan() -> None:
        if cheat_busy:
            return
        cfg = _collect_cheat_inputs()
        if cfg is None:
            return
        targets, allowed, recursive, _workers = cfg
        cheats_root = _get_cheats_root()
        overwrite = not cheat_skip_existing_var.get()

        _set_cheat_busy(True, cancellable=False)
        cheat_progress["value"] = 0
        cheat_status_var.set("Scanning for cheat-capable ROMs...")
        _enqueue_cheat_log(f"Scanning {len(targets)} target(s)...")

        def _worker() -> None:
            try:
                jobs = scan_roms_for_cheats(
                    targets,
                    cheats_root=cheats_root,
                    allowed_systems=allowed,
                    recursive=recursive,
                )
                by_sys: dict[str, list[int]] = {}
                cached = 0
                for j in jobs:
                    entry = by_sys.setdefault(j.system.label, [0, 0])
                    entry[0] += 1
                    if j.already_cached:
                        entry[1] += 1
                        cached += 1
                to_cache = len(jobs) if overwrite else (len(jobs) - cached)

                def _done() -> None:
                    if not jobs:
                        cheat_status_var.set("Scan complete: no cheat-capable ROMs found.")
                        _enqueue_cheat_log("Scan found 0 supported ROM files.")
                    else:
                        summary = ", ".join(
                            f"{label}: {tot} ({tot - c} missing)"
                            for label, (tot, c) in sorted(by_sys.items())
                        )
                        cheat_status_var.set(
                            f"Scan complete: {len(jobs):,} ROM(s) found — {cached:,} cached, {to_cache:,} to check."
                        )
                        _enqueue_cheat_log(f"Found {len(jobs):,} ROM(s): {summary}")
                        _enqueue_cheat_log(f"Cheats destination: {cheats_root}")
                    _set_cheat_busy(False)

                _post_cheat_ui(_done)
            except Exception as exc:
                def _err() -> None:
                    cheat_status_var.set(f"Scan error: {exc}")
                    _enqueue_cheat_log(f"[ERR] Scan failed: {exc}")
                    _set_cheat_busy(False)

                _post_cheat_ui(_err)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_cheat_start() -> None:
        nonlocal cheat_pending_ambiguous, cheat_last_stats, cheat_last_engine
        if cheat_busy:
            return
        cfg = _collect_cheat_inputs()
        if cfg is None:
            return
        targets, allowed, recursive, workers = cfg
        cheats_root = _get_cheats_root()
        overwrite = not cheat_skip_existing_var.get()
        refresh_idx = cheat_refresh_idx_var.get()
        prefer_snes_wram = cheat_snes_wram_var.get()

        cheat_pending_ambiguous = []
        cheat_last_stats = None
        cheat_cancel_event.clear()
        _set_cheat_busy(True, cancellable=True)
        cheat_progress["value"] = 0
        cheat_status_var.set("Scanning ROMs...")
        _enqueue_cheat_log(
            f"Starting GemOS cheat cache -> {cheats_root} (workers={workers}, "
            f"{'overwrite existing' if overwrite else 'skip existing'}, "
            f"SNES={'WRAM/full' if prefer_snes_wram else 'Game Genie'})..."
        )

        def _worker() -> None:
            nonlocal cheat_latest_stats, cheat_pending_ambiguous, cheat_last_stats, cheat_last_engine
            try:
                jobs = scan_roms_for_cheats(
                    targets,
                    cheats_root=cheats_root,
                    allowed_systems=allowed,
                    recursive=recursive,
                )
                if not jobs:
                    def _none() -> None:
                        cheat_progress["value"] = 0
                        cheat_status_var.set("No supported ROMs found in the selected target(s).")
                        _enqueue_cheat_log("No supported ROMs found.")
                        _set_cheat_busy(False)

                    _post_cheat_ui(_none)
                    return

                cached_cnt = sum(1 for j in jobs if j.already_cached)
                need_cnt = len(jobs) if overwrite else (len(jobs) - cached_cnt)
                _enqueue_cheat_log(
                    f"Queued {len(jobs):,} ROM(s) ({cached_cnt:,} already cached, {need_cnt:,} to check)."
                )

                engine = CheatCacheEngine(cheats_root=cheats_root, refresh_indexes=refresh_idx)

                def _on_progress(stats: CheatBatchStats, job: CheatRomJob | None, outcome: str, detail: str) -> None:
                    nonlocal cheat_latest_stats
                    with cheat_ui_lock:
                        cheat_latest_stats = stats
                        if job is not None:
                            if outcome == "downloaded_crc":
                                cheat_log_queue.append(f"[CRC] [{job.system.label}] {job.rom_stem} -> {detail}")
                            elif outcome == "downloaded_unique":
                                cheat_log_queue.append(f"[OK] [{job.system.label}] {job.rom_stem} -> {detail}")
                            elif outcome == "ambiguous":
                                cheat_log_queue.append(f"[?] [{job.system.label}] {job.rom_stem} -> {detail}")
                            elif outcome == "not_found":
                                cheat_log_queue.append(f"[--] [{job.system.label}] {job.rom_stem} (no match)")
                            elif outcome == "error":
                                cheat_log_queue.append(f"[ERR] [{job.system.label}] {job.rom_stem}: {detail}")

                final_stats = engine.cache_batch(
                    jobs,
                    overwrite=overwrite,
                    prefer_snes_wram=prefer_snes_wram,
                    max_workers=workers,
                    cancel_event=cheat_cancel_event,
                    log_fn=_enqueue_cheat_log,
                    progress_fn=_on_progress,
                )

                def _done() -> None:
                    nonlocal cheat_latest_stats, cheat_pending_ambiguous, cheat_last_stats, cheat_last_engine
                    with cheat_ui_lock:
                        cheat_latest_stats = None
                    cheat_last_stats = final_stats
                    cheat_last_engine = engine
                    cheat_pending_ambiguous = list(final_stats.ambiguous_items)

                    prefix = "Cancelled:" if final_stats.cancelled else "Done:"
                    banner = _format_cheat_banner(final_stats, prefix=prefix)
                    _enqueue_cheat_log(banner)
                    if not cheat_pending_ambiguous or final_stats.cancelled:
                        for recap_line in format_cheat_recap(final_stats):
                            _enqueue_cheat_log(recap_line)
                    else:
                        _enqueue_cheat_log(
                            f"[!] {len(cheat_pending_ambiguous)} ROM(s) have multiple candidate versions "
                            f"that could not be resolved by ROM hash — opening version picker..."
                        )
                    _set_cheat_busy(False)
                    cheat_progress["value"] = (
                        (final_stats.processed / final_stats.total * 100.0)
                        if final_stats.total
                        else 100.0
                    )
                    cheat_status_var.set(banner)
                    if cheat_pending_ambiguous and not final_stats.cancelled:
                        root.after(100, _open_cheat_review_dialog)

                _post_cheat_ui(_done)
            except Exception as exc:
                def _err() -> None:
                    nonlocal cheat_latest_stats
                    with cheat_ui_lock:
                        cheat_latest_stats = None
                    _enqueue_cheat_log(f"[ERR] Cheat caching failed: {exc}")
                    _set_cheat_busy(False)
                    cheat_status_var.set(f"Cheat caching failed: {exc}")

                _post_cheat_ui(_err)

        threading.Thread(target=_worker, daemon=True).start()

    def _on_cheat_cancel() -> None:
        if not cheat_busy:
            return
        cheat_cancel_event.set()
        cheat_cancel_btn.configure(state="disabled")
        cheat_status_var.set("Cancelling cheat cache — waiting for active tasks to finish...")
        _enqueue_cheat_log("[!] Cancel requested...")

    cheat_change_sd_btn.configure(command=_on_cheat_change_sd)
    cheat_scope_sd_rb.configure(command=_sync_cheat_folder_controls)
    cheat_scope_folders_rb.configure(command=_sync_cheat_folder_controls)
    cheat_add_folder_btn.configure(command=_on_cheat_add_folder)
    cheat_rm_folder_btn.configure(command=_on_cheat_rm_folder)
    cheat_clear_folders_btn.configure(command=_on_cheat_clear_folders)
    cheat_sys_all_btn.configure(command=lambda: [v.set(True) for v in cheat_sys_vars.values()])
    cheat_sys_none_btn.configure(command=lambda: [v.set(False) for v in cheat_sys_vars.values()])
    cheat_scan_btn.configure(command=_on_cheat_scan)
    cheat_start_btn.configure(command=_on_cheat_start)
    cheat_cancel_btn.configure(command=_on_cheat_cancel)
    cheat_review_btn.configure(command=_open_cheat_review_dialog)
    cheat_clear_log_btn.configure(command=_on_clear_cheat_log)

    _sync_cheat_folder_controls()

    def _on_close() -> None:
        art_cancel_event.set()
        cheat_cancel_event.set()
        root.destroy()

    root.protocol("WM_DELETE_WINDOW", _on_close)

    root.after(100, reload_data)
    root.mainloop()


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Manage Game Bub FPGA cores (cores.gamebub.net), GemOS RAW box art, and GemOS cheats."
    )
    parser.add_argument("--version", action="version", version=f"GemOSUpdater {__version__}")
    parser.add_argument("--update-all", action="store_true", help="Update all installed cores with newer versions")
    parser.add_argument(
        "--scrape-art",
        nargs="*",
        metavar="PATH",
        default=None,
        help="Scrape GemOS RAW box art for given ROM folder(s)/file(s), or entire SD card if omitted",
    )
    parser.add_argument(
        "--cache-cheats",
        nargs="*",
        metavar="PATH",
        default=None,
        help="Cache GemOS Libretro .cht cheats for given ROM folder(s)/file(s), or entire SD card if omitted",
    )
    parser.add_argument(
        "--sd-root",
        type=Path,
        default=None,
        help="Override SD card root directory (saves to <sd-root>/art or <sd-root>/cheats)",
    )
    parser.add_argument(
        "--systems",
        type=str,
        default=None,
        help="Comma-separated systems (art: gb,gbc,gba,nes,snes,n64,md; cheats: gb,gbc,gba,nes,snes,md). Default: all",
    )
    parser.add_argument(
        "--overwrite",
        action="store_true",
        help="Re-download and overwrite existing .raw box art or .cht cheat files",
    )
    parser.add_argument(
        "--refresh-indexes",
        action="store_true",
        help="Force refresh of cached Libretro, LaunchBox, and No-Intro DAT indexes",
    )
    parser.add_argument(
        "--snes-game-genie",
        action="store_true",
        help="For SNES cheat caching, prefer Game Genie-only sets instead of full WRAM/master sets",
    )
    parser.add_argument(
        "--non-interactive",
        action="store_true",
        help="Do not prompt interactively for ambiguous multi-candidate cheat ROMs in CLI mode",
    )
    parser.add_argument(
        "--workers",
        type=int,
        default=8,
        help="Number of concurrent download workers (1-16, default: 8)",
    )
    parser.add_argument(
        "--no-recursive",
        action="store_true",
        help="Only scan top-level ROM files inside specified folder(s)",
    )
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
        failures = 0
        for item in updates:
            if not install_or_update_core(item.remote, item.installed):
                failures += 1
        return 1 if failures else 0

    if args.scrape_art is not None:
        try:
            allowed_systems = parse_boxart_systems_arg(args.systems)
        except ValueError as exc:
            print(f"[ERR] {exc}")
            return 2
        sd_root = args.sd_root.resolve() if args.sd_root else SCRIPT_DIR
        art_root = sd_root / "art"
        targets = [Path(p).resolve() for p in args.scrape_art] if args.scrape_art else [sd_root]
        return run_cli_boxart_scrape(
            targets=targets,
            art_root=art_root,
            allowed_systems=allowed_systems,
            overwrite=args.overwrite,
            refresh_indexes=args.refresh_indexes,
            workers=args.workers,
            recursive=not args.no_recursive,
        )

    if args.cache_cheats is not None:
        try:
            allowed_systems = parse_cheat_systems_arg(args.systems)
        except ValueError as exc:
            print(f"[ERR] {exc}")
            return 2
        sd_root = args.sd_root.resolve() if args.sd_root else SCRIPT_DIR
        cheats_root = sd_root / "cheats"
        targets = [Path(p).resolve() for p in args.cache_cheats] if args.cache_cheats else [sd_root]
        return run_cli_cheat_cache(
            targets=targets,
            cheats_root=cheats_root,
            allowed_systems=allowed_systems,
            overwrite=args.overwrite,
            refresh_indexes=args.refresh_indexes,
            prefer_snes_wram=not args.snes_game_genie,
            workers=args.workers,
            recursive=not args.no_recursive,
            interactive=not args.non_interactive,
        )

    try:
        launch_gui()
        return 0
    except Exception as exc:
        print(f"Could not launch GUI: {exc}")
        return 1


if __name__ == "__main__":
    sys.exit(main())