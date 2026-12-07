#!/usr/bin/env python3
"""Unit tests for gem-update.py (standard library only)."""

from __future__ import annotations

import importlib.util
import io
import json
import sys
import tarfile
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

_MOD_PATH = Path(__file__).resolve().parent / "gem-update.py"
_SPEC = importlib.util.spec_from_file_location("gem_update", _MOD_PATH)
assert _SPEC and _SPEC.loader
gu = importlib.util.module_from_spec(_SPEC)
sys.modules["gem_update"] = gu
_SPEC.loader.exec_module(gu)


class VersionComparisonTests(unittest.TestCase):
    def test_trailing_zero_versions_are_equal(self) -> None:
        r = gu.RemoteCore("a.Core", "Core", "a", "1.2.0", "2026-01-01", "")
        loc = gu.InstalledCore("a.Core", "Core", "a", "1.2", "2026-01-01", Path("/tmp"))
        self.assertFalse(gu.is_remote_newer(r, loc))

    def test_release_newer_than_prerelease(self) -> None:
        r = gu.RemoteCore("a.Core", "Core", "a", "1.2.0", "2026-01-01", "")
        loc = gu.InstalledCore("a.Core", "Core", "a", "1.2.0-rc1", "2026-01-01", Path("/tmp"))
        self.assertTrue(gu.is_remote_newer(r, loc))

    def test_newer_date_triggers_update_on_same_version(self) -> None:
        r = gu.RemoteCore("a.Core", "Core", "a", "1.0.0", "2026-05-10", "")
        loc = gu.InstalledCore("a.Core", "Core", "a", "1.0.0", "2026-04-01", Path("/tmp"))
        self.assertTrue(gu.is_remote_newer(r, loc))


class DirectoryParsingTests(unittest.TestCase):
    def test_parse_html_table_directory(self) -> None:
        html = """
        <html><body><table>
          <tr><th>Name</th><th>Author</th><th>Version</th><th>Updated</th><th>Download</th></tr>
          <tr>
            <td><div>NES Core</div><div>jeremy.NES</div><div>Nintendo Entertainment System FPGA core</div></td>
            <td>jeremy</td>
            <td>v1.4.2</td>
            <td>2026-03-15</td>
            <td><a href="/downloads/jeremy.NES-1.4.2.zip">Download</a></td>
          </tr>
        </table></body></html>
        """
        cores = gu.parse_remote_directory(html, "https://cores.gamebub.net/")
        self.assertEqual(len(cores), 1)
        c = cores[0]
        self.assertEqual(c.core_id, "jeremy.NES")
        self.assertEqual(c.name, "NES Core")
        self.assertEqual(c.version, "1.4.2")
        self.assertEqual(c.updated_date, "2026-03-15")
        self.assertEqual(c.download_url, "https://cores.gamebub.net/downloads/jeremy.NES-1.4.2.zip")

    def test_parse_json_rejects_traversal_core_id(self) -> None:
        blob = json.dumps([
            {"id": "../evil", "name": "Evil", "version": "1.0.0"},
            {"id": "author.Good", "name": "Good", "version": "1.0.0"},
        ])
        cores = gu.parse_remote_directory(blob)
        self.assertEqual([c.core_id for c in cores], ["author.Good"])


class ArchiveSecurityAndInstallTests(unittest.TestCase):
    def test_zip_slip_sibling_prefix_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dest = root / "extract"
            dest.mkdir()
            zpath = root / "evil.zip"
            with zipfile.ZipFile(zpath, "w") as zf:
                zf.writestr("../extract_sibling/pwned.txt", "bad")
            with self.assertRaises(RuntimeError):
                gu._safe_extract_zip(zpath, dest)

    def test_tar_symlink_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            dest = root / "extract"
            dest.mkdir()
            tpath = root / "evil.tar.gz"
            with tarfile.open(tpath, "w:gz") as tf:
                info = tarfile.TarInfo("link")
                info.type = tarfile.SYMTYPE
                info.linkname = "/etc/passwd"
                tf.addfile(info)
            with self.assertRaises(RuntimeError):
                gu._safe_extract_tar(tpath, dest)

    def test_atomic_replace_rolls_back_on_copy_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "author.Core"
            target.mkdir()
            (target / "keep.txt").write_text("original", encoding="utf-8")
            source = root / "new_src"
            source.mkdir()

            with mock.patch("shutil.copytree", side_effect=OSError("disk full")):
                with self.assertRaises(OSError):
                    gu._replace_dir_atomically(source, target)

            self.assertTrue((target / "keep.txt").exists())
            self.assertEqual((target / "keep.txt").read_text(encoding="utf-8"), "original")

    def test_install_and_remove_core_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            buf = io.BytesIO()
            with zipfile.ZipFile(buf, "w") as zf:
                zf.writestr("wrapper/author.Test/core.json", json.dumps({"metadata": {"name": "Test", "version": "2.0.0"}}))
                zf.writestr("wrapper/author.Test/core.bit", b"BITSTREAM")
            zip_bytes = buf.getvalue()

            remote = gu.RemoteCore(
                core_id="author.Test",
                name="Test",
                author="author",
                version="2.0.0",
                updated_date="2026-06-01",
                description="Test core",
                download_url="https://example.invalid/test.zip",
            )

            with (
                mock.patch.object(gu, "SCRIPT_DIR", sd),
                mock.patch.object(gu, "CORES_DIR", sd / "cores"),
                mock.patch.object(gu, "STATE_FILE", sd / ".gamebub_cores_state.json"),
                mock.patch.object(gu, "fetch_url_bytes_and_name", return_value=(zip_bytes, remote.download_url, "test.zip")),
            ):
                logs: list[str] = []
                ok = gu.install_or_update_core(remote, None, log_fn=logs.append)
                self.assertTrue(ok)
                self.assertTrue((sd / "cores" / "author.Test" / "core.bit").exists())

                installed = gu.scan_installed_cores()
                self.assertIn("author.Test", installed)
                self.assertEqual(installed["author.Test"].version, "2.0.0")

                removed = gu.remove_core_direct("author.Test", installed, log_fn=logs.append)
                self.assertTrue(removed)
                self.assertFalse((sd / "cores" / "author.Test").exists())

    def test_version_marker_and_user_agent(self) -> None:
        self.assertRegex(gu.__version__, r"^\d+\.\d+(?:\.\d+)?$")
        self.assertIn(f"GemOSUpdater/{gu.__version__}", gu.USER_AGENT)


if __name__ == "__main__":
    unittest.main()
