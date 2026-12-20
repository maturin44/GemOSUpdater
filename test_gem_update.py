#!/usr/bin/env python3
"""Unit tests for gem-update.py."""

from __future__ import annotations

import gzip
import importlib.util
import io
import json
import struct
import sys
import tarfile
import tempfile
import threading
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

    def test_parse_html_author_with_digits_not_mistaken_for_version(self) -> None:
        html = """
        <html><body><table id="cores-table">
          <thead><tr><th>Core</th><th>Author</th><th>Version</th><th>Date</th><th class="col-actions"></th></tr></thead>
          <tbody>
            <tr>
              <td class="col-core"><div class="core-name">Sega Mega Drive</div><div class="core-id">Maturin44.MegaDrive</div></td>
              <td class="col-author">Maturin44</td>
              <td class="col-version"><a href="https://github.com/maturin44/md/releases/tag/v0.1.0">0.1.0</a></td>
              <td class="col-date">—</td>
              <td class="col-actions"><a href="https://github.com/maturin44/md/releases/download/v0.1.0/md.zip">DL</a></td>
            </tr>
            <tr>
              <td class="col-core"><div class="core-name">3DO</div><div class="core-id">apolkosnik.3DO</div></td>
              <td class="col-author">srg320, apolkosnik</td>
              <td class="col-version"><a href="https://github.com/apolkosnik/3do/releases/tag/v0.11.0">0.11.0</a></td>
              <td class="col-date">2026-11-19</td>
              <td class="col-actions"><a href="https://github.com/apolkosnik/3do/releases/download/v0.11.0/3do.zip">DL</a></td>
            </tr>
            <tr>
              <td class="col-core"><div class="core-name">Boogie Wings (DECO-16)</div><div class="core-id">yank.BoogieWings</div></td>
              <td class="col-author">rmonic79, yank</td>
              <td class="col-version"><a href="https://github.com/yank/bw/releases/tag/v1.0.0">1.0.0</a></td>
              <td class="col-date">2026-12-04</td>
              <td class="col-actions"><a href="https://github.com/yank/bw/releases/download/v1.0.0/bw.zip">DL</a></td>
            </tr>
          </tbody>
        </table></body></html>
        """
        by_id = {c.core_id: c for c in gu.parse_remote_directory(html, "https://cores.gamebub.net/")}
        self.assertEqual(by_id["Maturin44.MegaDrive"].author, "Maturin44")
        self.assertEqual(by_id["Maturin44.MegaDrive"].version, "0.1.0")
        self.assertEqual(by_id["Maturin44.MegaDrive"].updated_date, "")
        self.assertEqual(by_id["apolkosnik.3DO"].author, "srg320, apolkosnik")
        self.assertEqual(by_id["apolkosnik.3DO"].version, "0.11.0")
        self.assertEqual(by_id["yank.BoogieWings"].author, "rmonic79, yank")
        self.assertEqual(by_id["yank.BoogieWings"].version, "1.0.0")

    def test_parse_html_headerless_table_and_placeholder_version(self) -> None:
        html = """
        <html><body><table>
          <tr>
            <td><div>Sega Mega Drive</div><div>Maturin44.MegaDrive</div></td>
            <td>Maturin44</td>
            <td>0.1.0</td>
            <td>2026-12-12</td>
            <td><a href="/downloads/md.zip">Download</a></td>
          </tr>
          <tr>
            <td><div>No Version Core</div><div>User99.NoVer</div></td>
            <td>User99</td>
            <td>—</td>
            <td>—</td>
            <td><a href="/downloads/nv.zip">Download</a></td>
          </tr>
        </table></body></html>
        """
        by_id = {c.core_id: c for c in gu.parse_remote_directory(html, "https://cores.gamebub.net/")}
        self.assertEqual(by_id["Maturin44.MegaDrive"].author, "Maturin44")
        self.assertEqual(by_id["Maturin44.MegaDrive"].version, "0.1.0")
        self.assertEqual(by_id["User99.NoVer"].author, "User99")
        self.assertEqual(by_id["User99.NoVer"].version, "0.0.0")

    def test_parse_html_core_id_not_stolen_by_dotted_description(self) -> None:
        html = """
        <html><body><table>
          <thead><tr><th>Core</th><th>Author</th><th>Version</th><th>Date</th></tr></thead>
          <tbody><tr>
            <td class="col-core">
              <div class="core-name">Atari 2600</div>
              <div class="core-desc">Supports e.g. foo.bar cartridge ROMs</div>
              <div class="core-id">Wenwald.2600</div>
            </td>
            <td class="col-author">Wenwald</td>
            <td class="col-version">1.3.0</td>
            <td class="col-date">2026-11-20</td>
          </tr></tbody>
        </table></body></html>
        """
        cores = gu.parse_remote_directory(html, "https://cores.gamebub.net/")
        self.assertEqual(len(cores), 1)
        self.assertEqual(cores[0].core_id, "Wenwald.2600")
        self.assertEqual(cores[0].version, "1.3.0")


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
        self.assertRegex(gu.__version__, r"^\d+\.\d+(?:\.\d+)?(?:-[A-Za-z0-9.]+)?$")
        self.assertIn(f"GemOSUpdater/{gu.__version__}", gu.USER_AGENT)

    @staticmethod
    def _make_zip(entries: dict[str, bytes | str]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, content in entries.items():
                zf.writestr(name, content)
        return buf.getvalue()

    def _run_install(self, sd: Path, core_id: str, payload: bytes, filename: str = "core.zip") -> tuple[bool, list[str]]:
        remote = gu.RemoteCore(
            core_id=core_id,
            name=core_id,
            author=core_id.split(".", 1)[0],
            version="1.0.0",
            updated_date="2026-12-01",
            description="Test core",
            download_url=f"https://example.invalid/{filename}",
        )
        logs: list[str] = []
        with (
            mock.patch.object(gu, "SCRIPT_DIR", sd),
            mock.patch.object(gu, "CORES_DIR", sd / "cores"),
            mock.patch.object(gu, "STATE_FILE", sd / ".gamebub_cores_state.json"),
            mock.patch.object(gu, "fetch_url_bytes_and_name", return_value=(payload, remote.download_url, filename)),
        ):
            ok = gu.install_or_update_core(remote, None, log_fn=logs.append)
        return ok, logs

    def test_extracts_only_cores_folder_and_discards_docs_and_source(self) -> None:
        zip_bytes = self._make_zip({
            "README.md": "readme",
            "LICENSE": "gpl",
            "SOURCE.txt": "source info",
            "docs/guide.md": "docs",
            "src/rtl/top.v": "module top; endmodule",
            "firmware.uf2": b"UF2",
            "cores/Wenwald.2600/core.json": json.dumps({"metadata": {"id": "Wenwald.2600", "name": "2600", "version": "1.3.0"}}),
            "cores/Wenwald.2600/files.json": "{}",
            "cores/Wenwald.2600/2600_rev4.bit": b"BITSTREAM",
            "cores/Wenwald.2600/bios.rom": b"BIOSDATA",
        })
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            ok, _ = self._run_install(sd, "Wenwald.2600", zip_bytes)
            self.assertTrue(ok)
            installed_dir = sd / "cores" / "Wenwald.2600"
            names = sorted(p.relative_to(installed_dir).as_posix() for p in installed_dir.rglob("*") if p.is_file())
            self.assertEqual(names, ["2600_rev4.bit", "bios.rom", "core.json", "files.json"])

    def test_extracts_matching_core_from_multi_core_archive(self) -> None:
        zip_bytes = self._make_zip({
            "INSTALL.txt": "instructions",
            "dock-firmware.uf2": b"UF2",
            "cores/apolkosnik.Minimig/core.json": json.dumps({"metadata": {"id": "apolkosnik.Minimig", "version": "0.11.0"}}),
            "cores/apolkosnik.Minimig/minimig.bit": b"MINIMIG",
            "cores/apolkosnik.Minimig040/core.json": json.dumps({"metadata": {"id": "apolkosnik.Minimig040", "version": "0.5.0"}}),
            "cores/apolkosnik.Minimig040/minimig040.bit": b"MINIMIG040",
        })
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            ok, _ = self._run_install(sd, "apolkosnik.Minimig040", zip_bytes)
            self.assertTrue(ok)
            installed_dir = sd / "cores" / "apolkosnik.Minimig040"
            names = sorted(p.name for p in installed_dir.iterdir())
            self.assertEqual(names, ["core.json", "minimig040.bit"])
            self.assertFalse((sd / "cores" / "apolkosnik.Minimig").exists())

    def test_prefers_shallowest_cores_folder_over_alternate_firmware_variant(self) -> None:
        zip_bytes = self._make_zip({
            "BUILD.json": "{}",
            "README.txt": "info",
            "cores/Retro-Bub.GG/core.json": json.dumps({"metadata": {"id": "Retro-Bub.GG", "version": "0.5.4"}}),
            "cores/Retro-Bub.GG/gg.bit": b"STANDARD_FW",
            "retrobub-firmware/cores/Retro-Bub.GG/core.json": json.dumps({"metadata": {"id": "Retro-Bub.GG", "version": "0.5.4"}}),
            "retrobub-firmware/cores/Retro-Bub.GG/gg.bit": b"RETROBUB_FW",
        })
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            ok, _ = self._run_install(sd, "Retro-Bub.GG", zip_bytes)
            self.assertTrue(ok)
            installed_dir = sd / "cores" / "Retro-Bub.GG"
            self.assertEqual((installed_dir / "gg.bit").read_bytes(), b"STANDARD_FW")
            self.assertFalse((installed_dir / "BUILD.json").exists())
            self.assertFalse((installed_dir / "retrobub-firmware").exists())

    def test_keeps_direct_cores_folder_with_bios_and_discards_source_docs(self) -> None:
        zip_bytes = self._make_zip({
            "release-v1/README.md": "readme",
            "release-v1/docs/manual.md": "manual",
            "release-v1/src/core.v": "module core; endmodule",
            "release-v1/cores/core.json": json.dumps({"metadata": {"name": "Direct", "version": "1.0.0"}}),
            "release-v1/cores/direct.bit": b"BIT",
            "release-v1/cores/bios/boot.rom": b"BIOS",
        })
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            ok, _ = self._run_install(sd, "author.Direct", zip_bytes)
            self.assertTrue(ok)
            installed_dir = sd / "cores" / "author.Direct"
            names = sorted(p.relative_to(installed_dir).as_posix() for p in installed_dir.rglob("*") if p.is_file())
            self.assertEqual(names, ["bios/boot.rom", "core.json", "direct.bit"])

    def test_prefers_cores_folder_over_non_cores_folder_with_bit_and_json(self) -> None:
        zip_bytes = self._make_zip({
            "build/author.Core/core.json": json.dumps({"metadata": {"id": "author.Core"}}),
            "build/author.Core/core.bit": b"DEV",
            "build/author.Core/debug.log": "debug",
            "cores/author.Core/core.json": json.dumps({"metadata": {"id": "author.Core"}}),
            "cores/author.Core/core.bit": b"RELEASE",
            "cores/author.Core/bios.bin": b"BIOS",
        })
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            ok, _ = self._run_install(sd, "author.Core", zip_bytes)
            self.assertTrue(ok)
            installed_dir = sd / "cores" / "author.Core"
            self.assertEqual((installed_dir / "core.bit").read_bytes(), b"RELEASE")
            self.assertTrue((installed_dir / "bios.bin").exists())
            self.assertFalse((installed_dir / "debug.log").exists())

    def test_falls_back_to_root_core_folder_without_cores_parent(self) -> None:
        zip_bytes = self._make_zip({
            "docs/README.md": "docs",
            "src/top.v": "module top; endmodule",
            "elipsitz.N64/core.json": json.dumps({"metadata": {"id": "elipsitz.N64", "version": "0.3.0"}}),
            "elipsitz.N64/N64.bit": b"N64BIT",
            "elipsitz.N64/n64rt.sys": b"RT",
            "elipsitz.N64/n64savedb.txt": "db",
        })
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            ok, _ = self._run_install(sd, "elipsitz.N64", zip_bytes)
            self.assertTrue(ok)
            installed_dir = sd / "cores" / "elipsitz.N64"
            names = sorted(p.relative_to(installed_dir).as_posix() for p in installed_dir.rglob("*") if p.is_file())
            self.assertEqual(names, ["N64.bit", "core.json", "n64rt.sys", "n64savedb.txt"])

    def test_rejects_source_only_archive_and_preserves_existing_core(self) -> None:
        zip_bytes = self._make_zip({
            "repo-main/README.md": "source repo",
            "repo-main/rtl/top.v": "module top; endmodule",
            "repo-main/metadata/core.json": json.dumps({"metadata": {"id": "author.Test"}}),
        })
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            existing = sd / "cores" / "author.Test"
            existing.mkdir(parents=True)
            (existing / "keep.bit").write_bytes(b"ORIGINAL")
            (existing / "core.json").write_text("{}", encoding="utf-8")

            ok, logs = self._run_install(sd, "author.Test", zip_bytes)
            self.assertFalse(ok)
            self.assertTrue(any("[ERR]" in line for line in logs))
            self.assertEqual((existing / "keep.bit").read_bytes(), b"ORIGINAL")

    def test_rejects_archive_missing_json_and_non_archive_downloads(self) -> None:
        bit_only_zip = self._make_zip({
            "cores/author.NoJson/core.bit": b"BITONLY",
        })
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            ok_zip, _ = self._run_install(sd, "author.NoJson", bit_only_zip)
            self.assertFalse(ok_zip)
            self.assertFalse((sd / "cores" / "author.NoJson").exists())

            ok_raw, _ = self._run_install(sd, "author.RawFile", b"plain text", filename="README.txt")
            self.assertFalse(ok_raw)
            self.assertFalse((sd / "cores" / "author.RawFile").exists())

    def test_ignores_macosx_metadata_and_appledouble_files(self) -> None:
        zip_bytes = self._make_zip({
            "__MACOSX/cores/author.Mac/._core.json": b"junk",
            "__MACOSX/cores/author.Mac/._core.bit": b"junk",
            "cores/author.Mac/core.json": json.dumps({"metadata": {"id": "author.Mac"}}),
            "cores/author.Mac/core.bit": b"REALBIT",
            "cores/author.Mac/._core.bit": b"junk",
            "cores/author.Mac/.DS_Store": b"junk",
        })
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            ok, _ = self._run_install(sd, "author.Mac", zip_bytes)
            self.assertTrue(ok)
            installed_dir = sd / "cores" / "author.Mac"
            names = sorted(p.relative_to(installed_dir).as_posix() for p in installed_dir.rglob("*") if p.is_file())
            self.assertEqual(names, ["core.bit", "core.json"])

    def test_rejects_ambiguous_multi_core_archive_with_no_match(self) -> None:
        zip_bytes = self._make_zip({
            "cores/a.One/core.json": json.dumps({"metadata": {"id": "a.One"}}),
            "cores/a.One/one.bit": b"ONE",
            "cores/b.Two/core.json": json.dumps({"metadata": {"id": "b.Two"}}),
            "cores/b.Two/two.bit": b"TWO",
        })
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            ok, _ = self._run_install(sd, "c.Three", zip_bytes)
            self.assertFalse(ok)
            self.assertFalse((sd / "cores" / "c.Three").exists())

    def test_accepts_core_json_referencing_nested_bitstream(self) -> None:
        zip_bytes = self._make_zip({
            "docs/README.md": "docs",
            "cores/author.SubBit/core.json": json.dumps({
                "metadata": {"id": "author.SubBit"},
                "bitstreams": [{"target": "gamebub_rev4", "filename": "bitstreams/rev4.bit"}],
            }),
            "cores/author.SubBit/bitstreams/rev4.bit": b"SUBBIT",
        })
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            ok, _ = self._run_install(sd, "author.SubBit", zip_bytes)
            self.assertTrue(ok)
            installed_dir = sd / "cores" / "author.SubBit"
            names = sorted(p.relative_to(installed_dir).as_posix() for p in installed_dir.rglob("*") if p.is_file())
            self.assertEqual(names, ["bitstreams/rev4.bit", "core.json"])

    def test_html_release_page_prefers_release_asset_over_source_archive(self) -> None:
        html = b"""
        <html><body>
          <a href="/owner/repo/archive/refs/tags/v1.0.zip">Source code (zip)</a>
          <a href="/owner/repo/releases/download/v1.0/owner.Core-v1.0.zip">owner.Core-v1.0.zip</a>
        </body></html>
        """
        picked = gu._extract_download_url_from_html(html, "https://github.com/owner/repo/releases/tag/v1.0")
        self.assertEqual(picked, "https://github.com/owner/repo/releases/download/v1.0/owner.Core-v1.0.zip")

    def test_extracts_pcengine_subfolder_directly_into_sd_cores(self) -> None:
        zip_bytes = self._make_zip({
            "cores/ToadyM.PcEngine/settings.json": "{}",
            "cores/ToadyM.PcEngine/PcEngine.bit": b"PCEBIT",
            "cores/ToadyM.PcEngine/files.json": "{}",
            "cores/ToadyM.PcEngine/core.json": json.dumps({"metadata": {"id": "ToadyM.PcEngine", "version": "1.0.2"}}),
        })
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            ok, _ = self._run_install(sd, "ToadyM.PcEngine", zip_bytes, filename="PcEngine_Gamebub.zip")
            self.assertTrue(ok)
            installed_dir = sd / "cores" / "ToadyM.PcEngine"
            self.assertTrue(installed_dir.is_dir())
            self.assertFalse((installed_dir / "cores").exists())
            names = sorted(p.relative_to(installed_dir).as_posix() for p in installed_dir.rglob("*") if p.is_file())
            self.assertEqual(names, ["PcEngine.bit", "core.json", "files.json", "settings.json"])

    def test_prefers_singular_core_folder_over_build_folder(self) -> None:
        zip_bytes = self._make_zip({
            "build/ToadyM.PcEngine/core.json": json.dumps({"metadata": {"id": "ToadyM.PcEngine"}}),
            "build/ToadyM.PcEngine/PcEngine.bit": b"BUILD",
            "core/ToadyM.PcEngine/core.json": json.dumps({"metadata": {"id": "ToadyM.PcEngine"}}),
            "core/ToadyM.PcEngine/PcEngine.bit": b"RELEASE",
            "docs/README.md": "docs",
        })
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            ok, _ = self._run_install(sd, "ToadyM.PcEngine", zip_bytes)
            self.assertTrue(ok)
            self.assertEqual((sd / "cores" / "ToadyM.PcEngine" / "PcEngine.bit").read_bytes(), b"RELEASE")

    def test_update_existing_core_preserves_bios_and_replaces_renamed_bitstream(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            installed_dir = sd / "cores" / "ToadyM.PcEngine"
            (installed_dir / "bios").mkdir(parents=True)
            (installed_dir / "bitstreams").mkdir(parents=True)

            # Pre-existing installed core + user BIOS files (both at root and inside subfolder) + old/nested .bit files
            (installed_dir / "core.json").write_text(
                json.dumps({"metadata": {"id": "ToadyM.PcEngine", "version": "1.0.0"}}),
                encoding="utf-8",
            )
            (installed_dir / "files.json").write_text('{"old": true}', encoding="utf-8")
            (installed_dir / "old_pce_v1.bit").write_bytes(b"OLD_BITSTREAM")
            (installed_dir / "bitstreams" / "legacy.BIT").write_bytes(b"OLD_NESTED_BIT")
            (installed_dir / "syscard3.pce").write_bytes(b"USER_BIOS_ROOT")
            (installed_dir / "bios" / "gexpress.pce").write_bytes(b"USER_BIOS_SUBDIR")

            dir_inode_before = installed_dir.stat().st_ino

            # New core release with renamed bitstream, updated JSONs, and a bundled helper file inside bios/
            zip_bytes = self._make_zip({
                "cores/ToadyM.PcEngine/core.json": json.dumps({"metadata": {"id": "ToadyM.PcEngine", "version": "1.1.0"}}),
                "cores/ToadyM.PcEngine/files.json": '{"old": false, "v": 2}',
                "cores/ToadyM.PcEngine/PcEngine_v2.bit": b"NEW_BITSTREAM",
                "cores/ToadyM.PcEngine/bios/README.txt": "place syscard3.pce here",
            })

            ok, _ = self._run_install(sd, "ToadyM.PcEngine", zip_bytes)
            self.assertTrue(ok)

            # Directory itself was updated in-place (not deleted and recreated)
            self.assertEqual(installed_dir.stat().st_ino, dir_inode_before)

            # User BIOS files are completely preserved
            self.assertEqual((installed_dir / "syscard3.pce").read_bytes(), b"USER_BIOS_ROOT")
            self.assertEqual((installed_dir / "bios" / "gexpress.pce").read_bytes(), b"USER_BIOS_SUBDIR")

            # Core files were overwritten / added cleanly
            self.assertEqual(json.loads((installed_dir / "core.json").read_text(encoding="utf-8"))["metadata"]["version"], "1.1.0")
            self.assertEqual((installed_dir / "files.json").read_text(encoding="utf-8"), '{"old": false, "v": 2}')
            self.assertEqual((installed_dir / "bios" / "README.txt").read_text(encoding="utf-8"), "place syscard3.pce here")

            # Stale .bit files were removed so only the new bitstream exists
            bit_files = sorted(p.relative_to(installed_dir).as_posix() for p in installed_dir.rglob("*") if p.is_file() and p.suffix.lower() == ".bit")
            self.assertEqual(bit_files, ["PcEngine_v2.bit"])
            self.assertEqual((installed_dir / "PcEngine_v2.bit").read_bytes(), b"NEW_BITSTREAM")

            # No leftover temp backup folder
            self.assertFalse((sd / "cores" / ".tmp_backup_ToadyM.PcEngine").exists())

    def test_in_place_update_rolls_back_bitstream_and_preserves_bios_on_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            target = root / "author.Core"
            target.mkdir()
            (target / "core.json").write_text('{"v": 1}', encoding="utf-8")
            (target / "old.bit").write_bytes(b"OLD_BIT")
            (target / "user_bios.bin").write_bytes(b"MY_BIOS")

            source = root / "new_src"
            (source / "extra").mkdir(parents=True)
            (source / "core.json").write_text('{"v": 2}', encoding="utf-8")
            (source / "new.bit").write_bytes(b"NEW_BIT")
            (source / "extra" / "new_asset.bin").write_bytes(b"ASSET")

            def _partial_fail(src: Path, dst: Path, **_kwargs) -> None:
                # Simulate writing one new file + new dir before disk fills up
                (Path(dst) / "extra").mkdir(exist_ok=True)
                (Path(dst) / "extra" / "new_asset.bin").write_bytes(b"PARTIAL")
                raise OSError("disk full")

            with mock.patch("shutil.copytree", side_effect=_partial_fail):
                with self.assertRaises(OSError):
                    gu._replace_dir_atomically(source, target)

            # Original bitstream, original core.json, and user BIOS are all intact; partial files cleaned up
            self.assertEqual((target / "core.json").read_text(encoding="utf-8"), '{"v": 1}')
            self.assertEqual((target / "old.bit").read_bytes(), b"OLD_BIT")
            self.assertEqual((target / "user_bios.bin").read_bytes(), b"MY_BIOS")
            self.assertFalse((target / "new.bit").exists())
            self.assertFalse((target / "extra").exists())
            self.assertFalse((root / ".tmp_backup_author.Core").exists())


class BoxArtScraperTests(unittest.TestCase):
    @staticmethod
    def _make_png(w: int, h: int, color: tuple[int, ...], mode: str = "RGB") -> bytes:
        from PIL import Image

        img = Image.new(mode, (w, h), color)
        buf = io.BytesIO()
        img.save(buf, format="PNG")
        return buf.getvalue()

    @staticmethod
    def _make_jpeg(w: int, h: int, color: tuple[int, int, int]) -> bytes:
        from PIL import Image

        img = Image.new("RGB", (w, h), color)
        buf = io.BytesIO()
        img.save(buf, format="JPEG", quality=95)
        return buf.getvalue()

    @unittest.skipUnless(gu.has_pillow(), "Pillow not installed")
    def test_encode_gbar_header_and_argb1555_pixels(self) -> None:
        # Exact 140x140 images avoid resampling so every pixel matches ARGB1555 bit-for-bit
        cases = [
            ((255, 0, 0), 0xFC00),      # pure red:   1_11111_00000_00000
            ((0, 255, 0), 0x83E0),      # pure green: 1_00000_11111_00000
            ((0, 0, 255), 0x801F),      # pure blue:  1_00000_00000_11111
            ((255, 255, 255), 0xFFFF),  # white:      1_11111_11111_11111
            ((0, 0, 0), 0x8000),        # black:      1_00000_00000_00000
        ]
        for rgb, expected_px in cases:
            png = self._make_png(140, 140, rgb, mode="RGB")
            gbar, w, h = gu.encode_image_to_gbar_bytes(png)
            self.assertEqual((w, h), (140, 140))
            magic, hdr_w, hdr_h = struct.unpack_from("<4sHH", gbar, 0)
            self.assertEqual(magic, b"GBAR")
            self.assertEqual((hdr_w, hdr_h), (140, 140))
            self.assertEqual(len(gbar), 8 + 140 * 140 * 2)
            first_px = struct.unpack_from("<H", gbar, 8)[0]
            self.assertEqual(first_px, expected_px)

    @unittest.skipUnless(gu.has_pillow(), "Pillow not installed")
    def test_encode_gbar_aspect_scaling_rgba_and_jpeg(self) -> None:
        # Portrait 400x600 -> fits inside 140x140 as 93x140
        _, pw, ph = gu.encode_image_to_gbar_bytes(self._make_png(400, 600, (0, 128, 255)))
        self.assertEqual((pw, ph), (93, 140))

        # Landscape 600x400 -> fits inside 140x140 as 140x93
        _, lw, lh = gu.encode_image_to_gbar_bytes(self._make_png(600, 400, (0, 128, 255)))
        self.assertEqual((lw, lh), (140, 93))

        # Square odd size 29x29 rounds cleanly to 140x140 (not 139x139)
        _, sw, sh = gu.encode_image_to_gbar_bytes(self._make_png(29, 29, (255, 255, 255)))
        self.assertEqual((sw, sh), (140, 140))

        # Transparent RGBA composites onto opaque black (0x8000)
        rgba_png = self._make_png(140, 140, (255, 0, 0, 0), mode="RGBA")
        gbar_rgba, _, _ = gu.encode_image_to_gbar_bytes(rgba_png)
        self.assertEqual(struct.unpack_from("<H", gbar_rgba, 8)[0], 0x8000)

        # JPEG input decodes cleanly
        gbar_jpg, jw, jh = gu.encode_image_to_gbar_bytes(self._make_jpeg(280, 140, (255, 255, 255)))
        self.assertEqual((jw, jh), (140, 70))
        self.assertEqual(gbar_jpg[:4], b"GBAR")

    def test_detect_systems_and_scan_roms_filters_properly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            art_root = sd / "art"

            # Supported ROMs across all 7 GemOS systems
            (sd / "roms" / "gb").mkdir(parents=True)
            (sd / "roms" / "gb" / "Tetris (World).gb").write_bytes(b"GB")
            (sd / "roms" / "gbc").mkdir(parents=True)
            (sd / "roms" / "gbc" / "Pokemon Crystal.gbc").write_bytes(b"GBC")
            (sd / "roms" / "gba").mkdir(parents=True)
            (sd / "roms" / "gba" / "Metroid Fusion (USA).gba").write_bytes(b"GBA")
            (sd / "roms" / "nes").mkdir(parents=True)
            (sd / "roms" / "nes" / "Super Mario Bros. 3 (USA).nes").write_bytes(b"NES")
            (sd / "roms" / "snes").mkdir(parents=True)
            (sd / "roms" / "snes" / "Chrono Trigger (USA).sfc").write_bytes(b"SNES")
            (sd / "roms" / "n64").mkdir(parents=True)
            (sd / "roms" / "n64" / "Super Mario 64 (USA).z64").write_bytes(b"N64")
            (sd / "roms" / "md").mkdir(parents=True)
            (sd / "roms" / "md" / "Sonic 2.md").write_bytes(b"MD")

            # Valid MegaDrive .bin (contains "SEGA" in 0x100..0x10F) vs unrelated .bin
            md_bin = bytearray(0x200)
            md_bin[0x100:0x110] = b"SEGA GENESIS    "
            (sd / "roms" / "md" / "Streets of Rage.bin").write_bytes(bytes(md_bin))
            (sd / "roms" / "md" / "random_data.bin").write_bytes(b"\x00" * 0x200)

            # Directories & files that must be skipped
            (sd / "cores" / "author.Test").mkdir(parents=True)
            (sd / "cores" / "author.Test" / "bios.gb").write_bytes(b"SKIP")
            (sd / "bios").mkdir(parents=True)
            (sd / "bios" / "gba_bios.gba").write_bytes(b"SKIP")
            (sd / "saves").mkdir(parents=True)
            (sd / "saves" / "ignored.sfc").write_bytes(b"SKIP")
            (sd / "system").mkdir(parents=True)
            (sd / "system" / "firmware_asset.gba").write_bytes(b"SKIP")
            (sd / "roms" / "gb" / "._Tetris.gb").write_bytes(b"SKIP")

            # Pre-cached art for Tetris
            (art_root / "gb").mkdir(parents=True)
            (art_root / "gb" / "Tetris (World).raw").write_bytes(b"GBAR\x01\x00\x01\x00\x00\x80")

            jobs = gu.scan_roms_for_boxart([sd], art_root=art_root)
            found = {(j.system.key, j.rom_stem): j for j in jobs}
            self.assertEqual(
                set(found.keys()),
                {
                    ("gb", "Tetris (World)"),
                    ("gbc", "Pokemon Crystal"),
                    ("gba", "Metroid Fusion (USA)"),
                    ("nes", "Super Mario Bros. 3 (USA)"),
                    ("snes", "Chrono Trigger (USA)"),
                    ("n64", "Super Mario 64 (USA)"),
                    ("md", "Sonic 2"),
                    ("md", "Streets of Rage"),
                },
            )
            self.assertTrue(found[("gb", "Tetris (World)")].already_cached)
            self.assertFalse(found[("gba", "Metroid Fusion (USA)")].already_cached)
            self.assertEqual(found[("md", "Sonic 2")].art_path, art_root / "md" / "Sonic 2.raw")

            # Non-recursive scan on sd root finds nothing (ROMs live in roms/<sys>/)
            self.assertEqual(gu.scan_roms_for_boxart([sd], art_root=art_root, recursive=False), [])

            # System filter + folder target
            md_only = gu.scan_roms_for_boxart([sd / "roms" / "md"], art_root=art_root, allowed_systems={"md"})
            self.assertEqual([j.rom_stem for j in md_only], ["Sonic 2", "Streets of Rage"])

    def test_tokenize_title_and_matching_rules(self) -> None:
        self.assertEqual(gu._tokenize_title("Pokémon - Emerald Version (USA)")[0], ("pokemon", "emerald", "version"))
        self.assertEqual(gu._tokenize_title("Link's Awakening DX (USA)")[0], ("links", "awakening", "dx"))
        self.assertEqual(gu._tokenize_title("Pokemon Unbound v2.1.1.1 (USA)")[0], ("pokemon", "unbound"))
        self.assertEqual(gu._tokenize_title("Mega Man X2 (USA)")[0], ("mega", "man", "x2"))
        self.assertEqual(gu._tokenize_title("Final Fantasy IV (USA)")[0], ("final", "fantasy", "4"))
        self.assertEqual(gu._tokenize_title("Dragonyhm [ModRetro] [Homebrew]")[0], ("dragonyhm",))

        idx = gu._LibretroIndex([
            "Advance Wars (USA)",
            "Advance Wars 2 - Black Hole Rising (USA)",
            "Super Mario Bros. 3 (Europe)",
            "Super Mario Bros. 3 (USA)",
            "Super Mario Bros. 3 (USA) (Beta)",
            "Legend of Zelda, The - Link's Awakening (USA, Europe)",
        ])
        # Sequel number disambiguation
        self.assertEqual(idx.find_best("Advance Wars 2"), "Advance Wars 2 - Black Hole Rising (USA)")
        self.assertEqual(idx.find_best("Advance Wars"), "Advance Wars (USA)")
        # Region preference + retail over Beta
        self.assertEqual(idx.find_best("Super Mario Bros 3"), "Super Mario Bros. 3 (USA)")
        self.assertEqual(idx.find_best("Super Mario Bros 3 (Europe)"), "Super Mario Bros. 3 (Europe)")
        # Shifted article + apostrophe matching
        self.assertEqual(
            idx.find_best("The Legend of Zelda - Link's Awakening"),
            "Legend of Zelda, The - Link's Awakening (USA, Europe)",
        )

        lb = gu._LaunchBoxIndex([
            "Pokemon Unbound\tabc/unbound.jpg|abc/unbound.png",
            "Apotris\tabc/apotris.png",
        ])
        hit = lb.find_best("Pokemon Unbound v2.1.1.1")
        self.assertIsNotNone(hit)
        assert hit is not None
        self.assertEqual(hit, ("abc/unbound.jpg", "abc/unbound.png", "Pokemon Unbound"))

    def test_parse_boxart_systems_arg(self) -> None:
        self.assertIsNone(gu.parse_boxart_systems_arg(None))
        self.assertEqual(gu.parse_boxart_systems_arg("gb, MegaDrive, sfc"), {"gb", "md", "snes"})
        self.assertEqual(gu.parse_boxart_systems_arg("all"), set(gu.BOXART_SYSTEM_BY_KEY.keys()))
        with self.assertRaises(ValueError):
            gu.parse_boxart_systems_arg("gb,atari2600")

    @unittest.skipUnless(gu.has_pillow(), "Pillow not installed")
    def test_scrape_batch_dual_source_cache_and_cancel(self) -> None:
        red_png = self._make_png(200, 200, (255, 0, 0))
        blue_jpg = self._make_jpeg(200, 100, (0, 0, 255))

        class _FakeFetcher:
            def __init__(self) -> None:
                self.closed = False

            def fetch(self, url: str, **_kwargs) -> tuple[int, bytes, dict[str, str]]:
                if "Nintendo_-_Game_Boy_Advance/git/trees/master:Named_Boxarts" in url:
                    payload = json.dumps({
                        "tree": [{"path": "Metroid Fusion (USA).png"}]
                    }).encode("utf-8")
                    return 200, payload, {}
                if "Nintendo_-_Game_Boy/git/trees/master:Named_Boxarts" in url:
                    payload = json.dumps({"tree": [{"path": "Tetris (World).png"}]}).encode("utf-8")
                    return 200, payload, {}
                if url.endswith("/data/launchbox_index/gba.tsv.gz"):
                    return 200, gzip.compress(b"Pokemon Unbound\tlb/unbound.jpg\n"), {}
                if url.endswith("/data/launchbox_index/gb.tsv.gz"):
                    return 200, gzip.compress(b"Other Game\tlb/other.png\n"), {}
                if url.endswith("/data/launchbox_index/gbc.tsv.gz"):
                    # Tests GB -> GBC cross-check fallback!
                    return 200, gzip.compress(b"Dragonyhm\tlb/dragonyhm.jpg\n"), {}
                return 404, b"", {}

            def download_image(self, url: str, **_kwargs) -> tuple[str, bytes]:
                if "Metroid%20Fusion%20%28USA%29.png" in url or "Metroid%20Fusion%20(USA).png" in url:
                    return "ok", red_png
                if url.endswith("/lb/unbound.jpg") or url.endswith("/lb/dragonyhm.jpg"):
                    return "ok", blue_jpg
                return "not_found", b""

            def close_all(self) -> None:
                self.closed = True

        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            art_root = sd / "art"
            roms = sd / "roms"
            roms.mkdir()
            (roms / "Metroid Fusion (USA).gba").write_bytes(b"GBA")
            (roms / "Pokemon Unbound v2.1.1.gba").write_bytes(b"GBA")
            (roms / "Dragonyhm [ModRetro].gb").write_bytes(b"GB")
            (roms / "Unknown Homebrew XYZ.gba").write_bytes(b"GBA")
            (roms / "Already Cached.gba").write_bytes(b"GBA")
            (art_root / "gba").mkdir(parents=True)
            (art_root / "gba" / "Already Cached.raw").write_bytes(b"GBAR\x01\x00\x01\x00\x00\x80")

            jobs = gu.scan_roms_for_boxart([roms], art_root=art_root)
            fetcher = _FakeFetcher()
            engine = gu.BoxArtScraperEngine(art_root=art_root, fetcher=fetcher)
            logs: list[str] = []
            stats = engine.scrape_batch(jobs, overwrite=False, max_workers=4, log_fn=logs.append)

            self.assertTrue(fetcher.closed)
            self.assertEqual(stats.total, 5)
            self.assertEqual(stats.processed, 5)
            self.assertEqual(stats.found_libretro, 1)
            self.assertEqual(stats.found_launchbox, 2)  # Pokemon Unbound (GBA) + Dragonyhm (GB->GBC cross-check)
            self.assertEqual(stats.skipped_cached, 1)
            self.assertEqual(stats.not_found, 1)
            self.assertEqual(stats.errors, 0)
            self.assertEqual(stats.missing_items, [("GBA", "Unknown Homebrew XYZ")])
            self.assertEqual(stats.error_items, [])
            self.assertFalse(stats.cancelled)

            # Verify valid GBAR files and cached index files matching GemOS filenames
            metroid_raw = (art_root / "gba" / "Metroid Fusion (USA).raw").read_bytes()
            magic, mw, mh = struct.unpack_from("<4sHH", metroid_raw, 0)
            self.assertEqual((magic, mw, mh), (b"GBAR", 140, 140))
            self.assertEqual(len(metroid_raw), 8 + 140 * 140 * 2)

            unbound_raw = (art_root / "gba" / "Pokemon Unbound v2.1.1.raw").read_bytes()
            umagic, uw, uh = struct.unpack_from("<4sHH", unbound_raw, 0)
            self.assertEqual((umagic, uw, uh), (b"GBAR", 140, 70))

            self.assertTrue((art_root / "gb" / "Dragonyhm [ModRetro].raw").is_file())
            self.assertTrue((art_root / "gba" / ".index_v2.txt").is_file())
            self.assertTrue((art_root / "gba" / ".lb_index_v1.tsv").is_file())

            # Cancellation stops cleanly before downloading
            cancel_ev = threading.Event()
            cancel_ev.set()
            c_stats = engine.scrape_batch(jobs, overwrite=True, cancel_event=cancel_ev, log_fn=logs.append)
            self.assertTrue(c_stats.cancelled)

    def test_format_scrape_recap_missing_and_errors(self) -> None:
        # Clean run emits no recap block
        self.assertEqual(gu.format_scrape_recap(gu.ScrapeStats(total=5, processed=5, found_libretro=5)), [])

        # Missing items and errors are sorted by system then title
        stats = gu.ScrapeStats(
            total=4,
            processed=4,
            found_libretro=1,
            not_found=2,
            errors=1,
            missing_items=[("SNES", "Zelda Hack"), ("GBA", "Beta ROM")],
            error_items=[("MegaDrive", "Sonic Test", "network error")],
        )
        recap = "\n".join(gu.format_scrape_recap(stats))
        self.assertIn("SCRAPE RECAP (2 missing art, 1 error)", recap)
        self.assertIn("Missing Box Art (2):", recap)
        self.assertIn("  - [GBA] Beta ROM", recap)
        self.assertIn("  - [SNES] Zelda Hack", recap)
        self.assertIn("Errors (1):", recap)
        self.assertIn("  - [MegaDrive] Sonic Test: network error", recap)
        self.assertLess(recap.index("[GBA] Beta ROM"), recap.index("[SNES] Zelda Hack"))

    def test_v126_title_matching_subtitles_possessives_ligatures_and_regions(self) -> None:
        # Ligature folding (GemOS v1.2.6 title_match.hpp parity) + underscore version stripping
        self.assertEqual(gu._tokenize_title("Die Schlümpfe - Straße (Germany)")[0], ("die", "schlumpfe", "strasse"))
        self.assertEqual(gu._tokenize_title("Æon Flux & Cœur (Europe)")[0], ("aeon", "flux", "coeur"))
        self.assertEqual(gu._tokenize_title("xenocrisis_gold_v1_0_0")[0], ("xenocrisis", "gold"))

        idx = gu._LibretroIndex([
            "Getaway, The - High Speed II (USA)",
            "Jeep Jamboree - Off-Road Adventure (USA)",
            "Maui Mallard in Cold Shadow (USA)",
            "Muhammad Ali Heavyweight Boxing (USA, Europe)",
            "Turn and Burn - The F-14 Dogfight Simulator (USA)",
            "Barbie Superpack - Secret Agent + Groovy Games (USA)",
            "Dokapon - Monster Hunter (USA)",
            "Hobbit, The - The Prelude to the Lord of the Rings (USA)",
            "Ripping Friends, The - The World's Most Manly Men! (USA, Europe)",
            "Sportsmans Pack 2 in 1 - Cabela's Big Game Hunter + Rapala Pro Fishing (USA)",
            "Jim Henson's Muppets (USA)",
            "Disney Collection, The - QuackShot Starring Donald Duck + Castle of Illusion Starring Mickey Mouse (Europe)",
            "Water Margin - The Tales of Clouds and Winds (USA) (Unl)",
            "Xeno Crisis",
            "Xeno Crisis (World) (En,Ja,Fr,De,Es,It,Nl,Pt) (Unl)",
            "Hit the Ice - VHL - The Official Video Hockey League (USA)",
            "Home Improvement - Power Tool Pursuit! (USA)",
            "Musya - The Classic Japanese Tale of Horror (USA)",
            "Todd McFarlane's Spawn - The Video Game (USA)",
            "Advance Wars (USA)",
            "Advance Wars 2 - Black Hole Rising (USA)",
            "NHL '94 (USA, Europe)",
            "Legend of Zelda, The - Link's Awakening (USA, Europe)",
            "Legend of Zelda, The - Link's Awakening (Germany)",
            "Legend of Zelda, The - Link's Awakening (France)",
            "Legend of Zelda, The - Oracle of Ages (Europe) (En,Fr,De,Es,It)",
            "Legend of Zelda, The - Oracle of Ages (USA, Australia)",
            "Super Metroid (Japan, USA) (En,Ja)",
            "Super Metroid (USA, Europe) (En,Ja) (Virtual Console, Classic Mini, Switch Online)",
        ])

        # Exact main-title / subtitle matching
        self.assertEqual(idx.find_best("Getaway, The (USA)"), "Getaway, The - High Speed II (USA)")
        self.assertEqual(idx.find_best("Jeep Jamboree (USA)"), "Jeep Jamboree - Off-Road Adventure (USA)")
        self.assertEqual(idx.find_best("Turn and Burn (USA)"), "Turn and Burn - The F-14 Dogfight Simulator (USA)")
        self.assertEqual(idx.find_best("Barbie Superpack (USA)"), "Barbie Superpack - Secret Agent + Groovy Games (USA)")
        self.assertEqual(idx.find_best("Dokapon (USA)"), "Dokapon - Monster Hunter (USA)")
        self.assertEqual(idx.find_best("Hobbit, The (USA)"), "Hobbit, The - The Prelude to the Lord of the Rings (USA)")
        self.assertEqual(
            idx.find_best("Ripping Friends, The (USA, Europe)"),
            "Ripping Friends, The - The World's Most Manly Men! (USA, Europe)",
        )
        self.assertEqual(
            idx.find_best("Disney Collection, The (Europe)"),
            "Disney Collection, The - QuackShot Starring Donald Duck + Castle of Illusion Starring Mickey Mouse (Europe)",
        )
        self.assertEqual(
            idx.find_best("Water Margin (Eng)"),
            "Water Margin - The Tales of Clouds and Winds (USA) (Unl)",
        )
        self.assertEqual(idx.find_best("Hit the Ice (USA)"), "Hit the Ice - VHL - The Official Video Hockey League (USA)")
        self.assertEqual(idx.find_best("Home Improvement (USA)"), "Home Improvement - Power Tool Pursuit! (USA)")
        self.assertEqual(idx.find_best("Musya (USA)"), "Musya - The Classic Japanese Tale of Horror (USA)")

        # Possessive/singular stem + leading-phrase prefix + pack digits
        self.assertEqual(
            idx.find_best("Muhammad Ali's Boxing (USA, Europe)"),
            "Muhammad Ali Heavyweight Boxing (USA, Europe)",
        )
        self.assertEqual(idx.find_best("Maui Mallard (USA)"), "Maui Mallard in Cold Shadow (USA)")
        self.assertEqual(
            idx.find_best("Sportsman's Pack (USA)"),
            "Sportsmans Pack 2 in 1 - Cabela's Big Game Hunter + Rapala Pro Fishing (USA)",
        )

        # Creator/brand possessive prefix stripping
        self.assertEqual(idx.find_best("Muppets, The (USA)"), "Jim Henson's Muppets (USA)")
        self.assertEqual(idx.find_best("Spawn (USA)"), "Todd McFarlane's Spawn - The Video Game (USA)")

        # Compound title + single edition tag + underscore version
        self.assertEqual(idx.find_best("xenocrisis_gold_v1_0_0"), "Xeno Crisis")

        # GemOS v1.2.6 European region preferences + (USA, Australia) + VC/Switch Online demotion
        self.assertEqual(
            idx.find_best("Legend of Zelda, The - Link's Awakening (Germany)"),
            "Legend of Zelda, The - Link's Awakening (Germany)",
        )
        self.assertEqual(
            idx.find_best("Legend of Zelda, The - Link's Awakening (Fr)"),
            "Legend of Zelda, The - Link's Awakening (France)",
        )
        self.assertEqual(
            idx.find_best("Legend of Zelda, The - Oracle of Ages (USA)"),
            "Legend of Zelda, The - Oracle of Ages (USA, Australia)",
        )
        self.assertEqual(
            idx.find_best("Legend of Zelda, The - Oracle of Ages (Europe)"),
            "Legend of Zelda, The - Oracle of Ages (Europe) (En,Fr,De,Es,It)",
        )
        self.assertEqual(
            idx.find_best("Super Metroid (Japan, USA)"),
            "Super Metroid (Japan, USA) (En,Ja)",
        )

        # Safety / negative checks: never false-match sequels, utilities, or unrelated suffixes
        self.assertEqual(idx.find_best("Advance Wars (USA)"), "Advance Wars (USA)")
        self.assertIsNone(idx.find_best("NHL 20"))
        self.assertIsNone(idx.find_best("nanoloop287d"))
        self.assertIsNone(idx.find_best("ralasutura-advance_b0268"))
        self.assertIsNone(idx.find_best("rtcread_mb"))
        self.assertIsNone(idx.find_best("Awakening (USA)"))

    @unittest.skipUnless(gu.has_pillow(), "Pillow not installed")
    def test_v126_cdn_mirrors_and_nonblocking_launchbox_fallback(self) -> None:
        red_png = self._make_png(140, 140, (255, 0, 0))
        blue_png = self._make_png(140, 140, (0, 0, 255))
        seen_urls: list[str] = []

        class _MirrorFetcher:
            def fetch(self, url: str, **_kwargs) -> tuple[int, bytes, str]:
                seen_urls.append(url)
                # Simulate GitHub API 403 rate limit -> falls back to GemOS prebuilt libretro_index mirror
                if "api.github.com" in url:
                    return 403, b"rate limit exceeded", url
                if "raw.githubusercontent.com/maturin44/GemOS/main/data/libretro_index/gba.txt.gz" in url:
                    return 503, b"upstream blip", url
                if "cdn.jsdelivr.net/gh/maturin44/GemOS@main/data/libretro_index/gba.txt.gz" in url:
                    return 200, gzip.compress(b"Metroid Fusion (USA)\nDoom (USA)\n"), url
                # LaunchBox raw fails -> falls back to jsDelivr mirror
                if "raw.githubusercontent.com/maturin44/GemOS/main/data/launchbox_index/gba.tsv.gz" in url:
                    raise OSError("simulated fastly drop")
                if "cdn.jsdelivr.net/gh/maturin44/GemOS@main/data/launchbox_index/gba.tsv.gz" in url:
                    return 200, gzip.compress(b"Doom\tlb/doom.png\n"), url
                return 404, b"", url

            def download_image(self, url: str, **_kwargs) -> tuple[str, bytes]:
                seen_urls.append(url)
                # Metroid raw fails -> jsDelivr mirror succeeds
                if "raw.githubusercontent.com/libretro-thumbnails/" in url and "Metroid" in url:
                    return "error", b""
                if "cdn.jsdelivr.net/gh/libretro-thumbnails/" in url and "Metroid" in url:
                    return "ok", red_png
                # Doom fails on BOTH raw & jsDelivr -> LaunchBox still runs and succeeds!
                if "Doom" in url and "libretro-thumbnails" in url:
                    return "error", b""
                if url.endswith("/lb/doom.png"):
                    return "ok", blue_png
                return "not_found", b""

            def close_all(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            art_root = sd / "art"
            roms = sd / "roms"
            roms.mkdir()
            (roms / "Metroid Fusion (USA).gba").write_bytes(b"GBA")
            (roms / "Doom (USA).gba").write_bytes(b"GBA")

            jobs = gu.scan_roms_for_boxart([roms], art_root=art_root)
            engine = gu.BoxArtScraperEngine(art_root=art_root, fetcher=_MirrorFetcher())
            logs: list[str] = []
            stats = engine.scrape_batch(jobs, overwrite=False, max_workers=2, log_fn=logs.append)

            self.assertEqual(stats.found_libretro, 1)
            self.assertEqual(stats.found_launchbox, 1)
            self.assertEqual(stats.errors, 0)
            self.assertTrue((art_root / "gba" / ".index_v2.txt").is_file())
            self.assertTrue((art_root / "gba" / "Metroid Fusion (USA).raw").is_file())
            self.assertTrue((art_root / "gba" / "Doom (USA).raw").is_file())
            self.assertTrue(any("cdn.jsdelivr.net/gh/maturin44/GemOS@main/data/libretro_index/gba.txt.gz" in u for u in seen_urls))
            self.assertTrue(any("cdn.jsdelivr.net/gh/libretro-thumbnails/" in u for u in seen_urls))
            self.assertTrue(any("cdn.jsdelivr.net/gh/maturin44/GemOS@main/data/launchbox_index/gba.tsv.gz" in u for u in seen_urls))


class CheatCacheTests(unittest.TestCase):
    def test_detect_cheat_systems_and_scan_roms_including_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            cheats_root = sd / "cheats"

            (sd / "roms" / "gb").mkdir(parents=True)
            (sd / "roms" / "gb" / "Tetris.gb").write_bytes(b"GB")
            (sd / "roms" / "gbc").mkdir(parents=True)
            (sd / "roms" / "gbc" / "Crystal.gbc").write_bytes(b"GBC")
            (sd / "roms" / "gba").mkdir(parents=True)
            (sd / "roms" / "gba" / "Fusion.gba").write_bytes(b"GBA")
            # Sidecar .cht right next to GBA ROM should count as already_cached
            (sd / "roms" / "gba" / "Fusion.cht").write_text('cheats = 1\ncheat0_code = "00000000 0000"\n', encoding="utf-8")
            (sd / "roms" / "nes").mkdir(parents=True)
            (sd / "roms" / "nes" / "Mario3.nes").write_bytes(b"NES")
            (sd / "roms" / "nes" / "Disk.fds").write_bytes(b"FDS")  # unsupported by GemOS CheatEngine
            (sd / "roms" / "snes").mkdir(parents=True)
            (sd / "roms" / "snes" / "World.sfc").write_bytes(b"SNES")
            (sd / "roms" / "n64").mkdir(parents=True)
            (sd / "roms" / "n64" / "Mario64.z64").write_bytes(b"N64")  # unsupported by GemOS CheatEngine
            (sd / "roms" / "md").mkdir(parents=True)
            (sd / "roms" / "md" / "Sonic2.md").write_bytes(b"MD")
            md_bin = bytearray(0x200)
            md_bin[0x100:0x110] = b"SEGA MEGA DRIVE "
            (sd / "roms" / "md" / "Streets.bin").write_bytes(bytes(md_bin))
            (sd / "roms" / "md" / "junk.bin").write_bytes(b"\x00" * 0x200)

            # Canonical cached cheat for Tetris
            (cheats_root / "gb").mkdir(parents=True)
            (cheats_root / "gb" / "Tetris.cht").write_text('cheats = 2\ncheat0_code = "0101"\n', encoding="utf-8")

            # Skipped directories
            (sd / "cheats" / "gba").mkdir(parents=True)
            (sd / "cheats" / "gba" / "ignored.gba").write_bytes(b"SKIP")
            (sd / "system").mkdir(parents=True)
            (sd / "system" / "gemos_asset.gba").write_bytes(b"SKIP")

            jobs = gu.scan_roms_for_cheats([sd], cheats_root=cheats_root)
            by_key = {(j.system.key, j.rom_stem): j for j in jobs}
            self.assertEqual(
                set(by_key.keys()),
                {
                    ("gb", "Tetris"),
                    ("gbc", "Crystal"),
                    ("gba", "Fusion"),
                    ("nes", "Mario3"),
                    ("snes", "World"),
                    ("md", "Sonic2"),
                    ("md", "Streets"),
                },
            )
            self.assertTrue(by_key[("gb", "Tetris")].already_cached)
            self.assertTrue(by_key[("gba", "Fusion")].already_cached)
            self.assertFalse(by_key[("snes", "World")].already_cached)
            self.assertEqual(by_key[("md", "Sonic2")].cheat_path, cheats_root / "md" / "Sonic2.cht")

        # parse_cheat_systems_arg rejects n64
        self.assertEqual(gu.parse_cheat_systems_arg("gb, genesis, sfc"), {"gb", "md", "snes"})
        with self.assertRaises(ValueError):
            gu.parse_cheat_systems_arg("gba,n64")

    def test_rom_crc32_and_header_inspection(self) -> None:
        import zlib

        with tempfile.TemporaryDirectory() as td:
            d = Path(td)

            # SNES with 512-byte SMC copier header + valid LoROM header at 0x7FC0 (rev 1, USA)
            payload = bytearray(0x10000)
            hdr = 0x7FC0
            payload[hdr + 0x15] = 0x20  # LoROM
            payload[hdr + 0x19] = 0x01  # USA
            payload[hdr + 0x1A] = 0x33
            payload[hdr + 0x1B] = 0x01  # Rev 1
            payload[hdr + 0x1C : hdr + 0x20] = bytes([0xAA, 0x55, 0x55, 0xAA])
            payload[hdr + 0x3C : hdr + 0x3E] = bytes([0x00, 0x80])  # reset vec 0x8000 -> offset 0x0000
            payload[0x0000] = 0x78  # SEI opcode
            smc_rom = d / "game.smc"
            smc_rom.write_bytes(b"\x00" * 512 + bytes(payload))

            crcs = gu.compute_rom_crcs("snes", smc_rom)
            self.assertIsNotNone(crcs)
            assert crcs is not None
            self.assertEqual(crcs[0], zlib.crc32(payload) & 0xFFFFFFFF)
            self.assertIsNone(crcs[1])
            self.assertEqual(gu.inspect_rom_header_meta("snes", smc_rom), (1, "U"))

            # NES with 16-byte iNES header computes BOTH full and headerless CRCs
            nes_body = b"PRG_CHR_PAYLOAD_DATA"
            nes_raw = b"NES\x1a" + (b"\x00" * 12) + nes_body
            nes_rom = d / "game.nes"
            nes_rom.write_bytes(nes_raw)
            nes_crcs = gu.compute_rom_crcs("nes", nes_rom)
            self.assertEqual(
                nes_crcs,
                (zlib.crc32(nes_raw) & 0xFFFFFFFF, zlib.crc32(nes_body) & 0xFFFFFFFF),
            )

            # GBA header rev 2, Europe ('P')
            gba_buf = bytearray(0x200)
            gba_buf[0xAF] = ord("P")
            gba_buf[0xB2] = 0x96
            gba_buf[0xBC] = 2
            gba_rom = d / "game.gba"
            gba_rom.write_bytes(bytes(gba_buf))
            self.assertEqual(gu.inspect_rom_header_meta("gba", gba_rom), (2, "E"))

            # MegaDrive header rev 1 ('-01') and region 'U'
            md_buf = bytearray(0x400)
            md_buf[0x100:0x110] = b"SEGA GENESIS    "
            md_buf[0x180:0x18E] = b"GM 00001009-01"
            md_buf[0x1F0:0x1F3] = b"U  "
            md_rom = d / "game.md"
            md_rom.write_bytes(bytes(md_buf))
            self.assertEqual(gu.inspect_rom_header_meta("md", md_rom), (1, "U"))

    def test_nointro_dat_cheat_tree_and_candidate_scoring(self) -> None:
        dat_text = """
clrmamepro (
  name "Nintendo - Game Boy Advance"
)

game (
  name "Pokemon - FireRed Version (USA)"
  serial "BPRE"
  rom ( name "Pokemon - FireRed Version (USA).gba" size 16777216 crc dd88761c md5 0000 )
)
game (
  name "Game | With Pipe (USA) (Rev 1)"
  rom ( name "Game crc fake.gba" size 1024 crc 1234abcd serial "ABCD" )
)
"""
        compact = gu.parse_nointro_dat_text(dat_text)
        self.assertEqual(
            compact,
            [
                "DD88761C|BPRE|Pokemon - FireRed Version (USA)",
                "1234ABCD|ABCD|Game - With Pipe (USA) (Rev 1)",
            ],
        )
        dat_idx = gu._NoIntroDatIndex(compact)
        self.assertEqual(dat_idx.lookup_crc(0xDD88761C), "Pokemon - FireRed Version (USA)")
        self.assertEqual(dat_idx.lookup_crc(0x00000000, 0x1234ABCD), "Game - With Pipe (USA) (Rev 1)")

        # Cheat tree parsing keeps extensionless files and drops .md/.txt/.xml/dotfiles
        tree = [
            {"path": "Pokemon - FireRed Version (USA) (Code Breaker).cht"},
            {"path": "Pokemon Unbound"},
            {"path": "README.md"},
            {"path": ".hidden"},
            {"path": "sub/nested.cht"},
        ]
        self.assertEqual(
            gu.parse_cheat_tree_entries(tree),
            ["Pokemon - FireRed Version (USA) (Code Breaker)", "Pokemon Unbound"],
        )

        # Revision parsing + exact match rules
        self.assertEqual(gu.extract_revision_tag("Game (USA) (Rev 1)"), (1, True))
        self.assertEqual(gu.extract_revision_tag("Game (USA) (Rev B)"), (2, True))
        self.assertEqual(gu.extract_revision_tag("Game (USA) (v1.2)"), (2, True))
        self.assertEqual(gu.extract_revision_tag("Game (USA)"), (0, False))
        self.assertTrue(
            gu.is_exact_version_match(
                "Pokemon - FireRed Version (USA) (Code Breaker)",
                "Pokemon - FireRed Version (USA)",
            )
        )
        self.assertFalse(
            gu.is_exact_version_match(
                "Pokemon - FireRed Version (USA, Europe) (Rev 1) (Code Breaker)",
                "Pokemon - FireRed Version (USA)",
            )
        )

        # SNES prefer_snes_wram flips plain/master vs (Game Genie) ordering on equal titles
        snes_idx = gu._CheatCatalogIndex([
            "Super Mario World (USA)",
            "Super Mario World (USA) (Game Genie)",
            "Super Mario World (Europe)",
        ])
        wram_cands = snes_idx.find_candidates("snes", "Super Mario World", target_rev=0, prefer_snes_wram=True)
        gg_cands = snes_idx.find_candidates("snes", "Super Mario World", target_rev=0, prefer_snes_wram=False)
        self.assertEqual(wram_cands[0].name, "Super Mario World (USA)")
        self.assertEqual(gg_cands[0].name, "Super Mario World (USA) (Game Genie)")

        # Cheat count parser (v1.2.6 raised MAX_CHEATS_PER_FILE to 512)
        self.assertEqual(gu.MAX_CHEATS_PER_FILE, 512)
        self.assertEqual(gu.count_cheats_in_bytes(b'cheats = 14\ncheat0_desc = "Inf HP"\n'), 14)
        self.assertEqual(gu.count_cheats_in_bytes(b'cheats = 400\ncheat0_desc = "Inf HP"\n'), 400)
        self.assertEqual(gu.count_cheats_in_bytes(b'cheats = 999\ncheat0_desc = "Inf HP"\n'), 512)
        self.assertEqual(gu.count_cheats_in_bytes(b'cheat0_code = "AA"\ncheat1_code = "BB"\n'), 2)

    def test_cheat_batch_crc_exact_auto_vs_ambiguous_deferral_and_cli_pick(self) -> None:
        import zlib

        firered_bytes = b"EXACT_FIRERED_USA_REV0_BYTES"
        firered_crc = f"{zlib.crc32(firered_bytes) & 0xFFFFFFFF:08X}"
        sample_cht = b'cheats = 3\ncheat0_desc = "Inf HP"\ncheat0_code = "8202423C 03E7"\n'

        class _FakeCheatFetcher:
            def __init__(self) -> None:
                self.closed = False

            def fetch(self, url: str, **_kwargs) -> tuple[int, bytes, str]:
                if "metadat/no-intro/Nintendo%20-%20Game%20Boy%20Advance.dat" in url:
                    dat = (
                        'game (\n'
                        '  name "Pokemon - FireRed Version (USA)"\n'
                        f'  rom ( name "fr.gba" size {len(firered_bytes)} crc {firered_crc} )\n'
                        ')\n'
                    ).encode("utf-8")
                    return 200, gzip.compress(dat), url
                if "git/trees/master:cht/Nintendo%20-%20Game%20Boy%20Advance" in url:
                    payload = json.dumps({
                        "tree": [
                            {"path": "Pokemon - FireRed Version (USA) (Code Breaker).cht"},
                            {"path": "Pokemon - FireRed Version (USA, Europe) (Rev 1) (Code Breaker).cht"},
                            {"path": "Pokemon - FireRed Version (Europe) (Code Breaker).cht"},
                            {"path": "Pokemon Unbound"},
                        ]
                    }).encode("utf-8")
                    return 200, payload, url
                if url.endswith("Pokemon%20-%20FireRed%20Version%20(USA)%20(Code%20Breaker).cht"):
                    return 200, sample_cht, url
                if url.endswith("Pokemon%20-%20FireRed%20Version%20(USA,%20Europe)%20(Rev%201)%20(Code%20Breaker).cht"):
                    return 200, sample_cht, url
                # Extensionless cheat file: .cht 404s, bare URL succeeds!
                if url.endswith("Pokemon%20Unbound.cht"):
                    return 404, b"", url
                if url.endswith("Pokemon%20Unbound"):
                    return 200, sample_cht, url
                return 404, b"", url

            def close_all(self) -> None:
                self.closed = True

        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            cheats_root = sd / "cheats"
            roms = sd / "roms"
            roms.mkdir()

            # 1. Hash-matched ROM (even with messy filename!) -> auto-downloaded via CRC exact match!
            (roms / "My FireRed Backup.gba").write_bytes(firered_bytes)
            # 2. Patched ROM (hash NOT in DAT) with multiple candidate revisions -> DEFERRED as ambiguous!
            (roms / "Pokemon - FireRed Version.gba").write_bytes(b"MODIFIED_PATCHED_ROM_BYTES")
            # 3. Single unique extensionless cheat match -> auto-downloaded!
            (roms / "Pokemon Unbound v2.1.1.gba").write_bytes(b"UNBOUND_HACK")
            # 4. No matches -> missing
            (roms / "Total Mystery Homebrew.gba").write_bytes(b"MYSTERY")
            # 5. Already cached
            (roms / "Already Done.gba").write_bytes(b"DONE")
            (cheats_root / "gba").mkdir(parents=True)
            (cheats_root / "gba" / "Already Done.cht").write_bytes(sample_cht)

            jobs = gu.scan_roms_for_cheats([roms], cheats_root=cheats_root)
            fetcher = _FakeCheatFetcher()
            engine = gu.CheatCacheEngine(cheats_root=cheats_root, fetcher=fetcher)
            logs: list[str] = []
            stats = engine.cache_batch(jobs, overwrite=False, max_workers=4, log_fn=logs.append)

            self.assertTrue(fetcher.closed)
            self.assertEqual(stats.total, 5)
            self.assertEqual(stats.processed, 5)
            self.assertEqual(stats.downloaded, 2)  # My FireRed Backup (CRC) + Pokemon Unbound (unique)
            self.assertEqual(stats.crc_matched, 1)
            self.assertEqual(stats.skipped_cached, 1)
            self.assertEqual(stats.ambiguous, 1)
            self.assertEqual(stats.not_found, 1)
            self.assertEqual(stats.errors, 0)

            self.assertTrue((cheats_root / "gba" / "My FireRed Backup.cht").is_file())
            self.assertTrue((cheats_root / "gba" / "Pokemon Unbound v2.1.1.cht").is_file())
            self.assertFalse((cheats_root / "gba" / "Pokemon - FireRed Version.cht").exists())

            # Shared GemOS DAT & catalog cache files exist in exact format
            self.assertTrue((cheats_root / ".dat_gba.txt").is_file())
            self.assertTrue((cheats_root / ".idx2_gba.txt").is_file())

            # Deferred ambiguous item carries all candidates and can be downloaded once user picks #2
            self.assertEqual(len(stats.ambiguous_items), 1)
            amb = stats.ambiguous_items[0]
            self.assertEqual(amb.job.rom_stem, "Pokemon - FireRed Version")
            self.assertFalse(amb.search_result.crc_matched)
            self.assertGreaterEqual(len(amb.search_result.candidates), 2)

            ok, cnt, _ = engine.download_candidate(
                amb.job,
                "Pokemon - FireRed Version (USA, Europe) (Rev 1) (Code Breaker)",
                catalog_sys=amb.search_result.catalog_sys,
            )
            self.assertTrue(ok)
            self.assertEqual(cnt, 3)
            self.assertTrue((cheats_root / "gba" / "Pokemon - FireRed Version.cht").is_file())

            # Recap cleanly lists missing and unresolved items
            recap = "\n".join(gu.format_cheat_recap(stats))
            self.assertIn("CHEAT RECAP (1 needing review, 1 missing cheats, 0 errors)", recap)
            self.assertIn("Pokemon - FireRed Version", recap)
            self.assertIn("Total Mystery Homebrew", recap)

    def test_cheat_search_v135_title_matching_sequel_safety_and_gb_plain_master(self) -> None:
        # Hyphenated A- prefix preserved (A-mazing -> amazing) while standalone article 'A' is still stripped
        self.assertEqual(gu._tokenize_title("A-mazing Tater (USA)")[0], ("amazing", "tater"))
        self.assertEqual(gu._tokenize_title("A Boy and His Blob (USA)")[0], ("boy", "his", "blob"))
        # Uppercase V + single digit kept as sequel/edition token; lowercase v2 / dotted v2.1 still stripped
        self.assertEqual(gu._tokenize_title("Micro Machines V3 (USA, Europe)")[0], ("micro", "machines", "v3"))
        self.assertEqual(gu._tokenize_title("Pokemon Unbound v2.1.1")[0], ("pokemon", "unbound"))
        self.assertEqual(gu._tokenize_title("Apotris v4")[0], ("apotris",))

        gb_idx = gu._CheatCatalogIndex([
            "Amazing Tater (USA)",
            "Bases Loaded for Game Boy (USA) (Game Genie)",
            "Bases Loaded for Game Boy (USA) (GameShark)",
            "Bases Loaded for Game Boy (USA)",
            "Joe _ Mac (USA) (GameShark)",
            "Joe _ Mac (USA) (Game Genie)",
            "Joe _ Mac (USA)",
            "Lock n' Chase - Lock 'n' Chase (World) (GameShark)",
            "Micro Machines V3 (USA, Europe) (GameShark)",
            "Micro Machines V3 (USA, Europe)",
            "Mortal Kombat II (USA, Europe) (GameShark)",
            "NBA All Star Challenge 2 (World) (Game Genie)",
            "NBA All-Star Challenge 2 (USA, Europe)",
            "Pokemon - Yellow Version - Special Pikachu Edition (USA, Europe) (GBC,SGB Enhanced)",
            "Pokemon - Yellow Version - Special Pikachu Edition (USA, Europe) (GameShark)",
            "Pokemon - Yellow Version - Special Pikachu Edition (USA, Europe) (Game Genie)",
            "Fastest Lap (USA, Japan) (GameShark)",
            "Fastest Lap (Japan, USA)",
            "Centipede (USA, Europe) (Xploder)",
            "Centipede (USA, Europe) (GameShark)",
            "Backyard Baseball (USA) (Code Breaker)",
            "Jeopardy! (USA)",
            "Jim Henson's Muppets (USA)",
        ])

        # Newly recovered titles
        tater = gb_idx.find_candidates("gb", "A-mazing Tater (USA)", target_rev=0)
        self.assertEqual([c.name for c in tater], ["Amazing Tater (USA)"])

        bases = gb_idx.find_candidates("gb", "Bases Loaded (USA)", target_rev=0)
        self.assertEqual(bases[0].name, "Bases Loaded for Game Boy (USA)")

        lock = gb_idx.find_candidates("gb", "Lock'n Chase (World)", target_rev=0)
        self.assertEqual([c.name for c in lock], ["Lock n' Chase - Lock 'n' Chase (World) (GameShark)"])

        muppets = gb_idx.find_candidates("gb", "Muppets, The (USA)", target_rev=0)
        self.assertEqual([c.name for c in muppets], ["Jim Henson's Muppets (USA)"])

        # GB/GBC prefers full plain master over GameShark / Game Genie / Xploder
        yellow = gb_idx.find_candidates(
            "gb",
            "Pokemon - Yellow Version - Special Pikachu Edition (USA, Europe) (CGB+SGB Enhanced)",
            target_rev=0,
        )
        self.assertEqual(
            yellow[0].name,
            "Pokemon - Yellow Version - Special Pikachu Edition (USA, Europe) (GBC,SGB Enhanced)",
        )
        joe = gb_idx.find_candidates("gb", "Joe & Mac (USA)", target_rev=0)
        self.assertEqual(joe[0].name, "Joe _ Mac (USA)")

        centipede = gb_idx.find_candidates("gb", "Centipede (USA, Europe)", target_rev=0)
        self.assertEqual(centipede[0].name, "Centipede (USA, Europe) (GameShark)")

        # Dangerous sequel / year / compilation / edition mismatches strictly rejected
        self.assertEqual(gb_idx.find_candidates("gb", "Micro Machines (USA, Europe)", target_rev=0), [])
        self.assertEqual(gb_idx.find_candidates("gb", "Mortal Kombat I & II (USA, Europe)", target_rev=0), [])
        self.assertEqual(gb_idx.find_candidates("gb", "NBA All Star Challenge (USA, Europe)", target_rev=0), [])
        self.assertEqual(gb_idx.find_candidates("gba", "Backyard Baseball 2006 (USA)", target_rev=0), [])
        self.assertEqual(gb_idx.find_candidates("gb", "Jeopardy! - Platinum Edition (USA)", target_rev=0), [])

        # Canonical exact version matching normalizes '&'->'_', hardware tags, region order, and article position
        self.assertTrue(gu.is_exact_version_match("Joe _ Mac (USA) (GameShark)", "Joe & Mac (USA)"))
        self.assertTrue(
            gu.is_exact_version_match(
                "Pokemon - Yellow Version - Special Pikachu Edition (USA, Europe) (GBC,SGB Enhanced)",
                "Pokemon - Yellow Version - Special Pikachu Edition (USA, Europe) (CGB+SGB Enhanced)",
            )
        )
        self.assertTrue(
            gu.is_exact_version_match(
                "Fastest Lap (USA, Japan) (GameShark)",
                "Fastest Lap (Japan, USA)",
            )
        )
        self.assertTrue(
            gu.is_exact_version_match(
                "Simpsons Itchy _ Scratchy, The - Miniature Golf Madness (USA, Europe) (GameShark)",
                "Simpsons, The - Itchy & Scratchy - Miniature Golf Madness (USA, Europe)",
            )
        )
        # Never treats different revision, different region, or (Rumbles) as exact match
        self.assertFalse(gu.is_exact_version_match("F-1 Race (World)", "F-1 Race (World) (Rev 1)"))
        self.assertFalse(gu.is_exact_version_match("Joe _ Mac (Europe)", "Joe & Mac (USA)"))
        self.assertFalse(gu.is_exact_version_match("Joe _ Mac (USA) (Rumbles)", "Joe & Mac (USA)"))

    def test_cheat_exact_version_and_single_version_auto_vs_revision_review(self) -> None:
        import zlib

        joe_bytes = b"JOE_AND_MAC_USA_REV0"
        joe_crc = f"{zlib.crc32(joe_bytes) & 0xFFFFFFFF:08X}"
        sample_cht = b'cheats = 5\ncheat0_desc = "Inf Lives"\ncheat0_code = "010500C0"\n'

        class _FakeGbFetcher:
            def fetch(self, url: str, **_kwargs) -> tuple[int, bytes, str]:
                if "metadat/no-intro/Nintendo%20-%20Game%20Boy.dat" in url:
                    dat = (
                        'game (\n'
                        '  name "Joe & Mac (USA)"\n'
                        f'  rom ( name "joe.gb" size {len(joe_bytes)} crc {joe_crc} )\n'
                        ')\n'
                    ).encode("utf-8")
                    return 200, gzip.compress(dat), url
                if "git/trees/master:cht/Nintendo%20-%20Game%20Boy" in url and "Color" not in url:
                    payload = json.dumps({
                        "tree": [
                            {"path": "Joe _ Mac (USA).cht"},
                            {"path": "Joe _ Mac (USA) (GameShark).cht"},
                            {"path": "Joe _ Mac (Europe).cht"},
                            {"path": "Adventures of Rocky (USA).cht"},
                            {"path": "Adventures of Rocky (USA) (Game Genie).cht"},
                            {"path": "F-1 Race (World).cht"},
                            {"path": "F-1 Race (World) (GameShark).cht"},
                            {"path": "Exclusive Game (Europe).cht"},
                            {"path": "Exclusive Game (Europe) (GameShark).cht"},
                        ]
                    }).encode("utf-8")
                    return 200, payload, url
                if "Nintendo%20-%20Game%20Boy%20Color" in url:
                    return 404, b"", url
                if url.endswith(".cht"):
                    return 200, sample_cht, url
                return 404, b"", url

            def close_all(self) -> None:
                pass

        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            cheats_root = sd / "cheats"
            roms = sd / "roms"
            roms.mkdir()
            # 1. CRC exact match despite '&' -> '_' AND multiple regions in catalog -> auto-download plain master!
            (roms / "Joe & Mac (USA).gb").write_bytes(joe_bytes)
            # 2. Non-CRC ROM where all candidates are ONE canonical ROM version (plain + Game Genie) -> auto-download!
            (roms / "Adventures of Rocky (USA).gb").write_bytes(b"ROCKY_NON_DAT")
            # 3. Rev A (Rev 1) ROM where catalog only has Rev 0 -> MUST defer to review!
            (roms / "F-1 Race (World) (Rev A).gb").write_bytes(b"F1_REV_A")
            # 4. Japan ROM where catalog only has Europe -> MUST defer to review!
            (roms / "Exclusive Game (Japan).gb").write_bytes(b"EXCL_JP")

            jobs = gu.scan_roms_for_cheats([roms], cheats_root=cheats_root)
            engine = gu.CheatCacheEngine(cheats_root=cheats_root, fetcher=_FakeGbFetcher())
            stats = engine.cache_batch(jobs, overwrite=False, max_workers=2, log_fn=lambda _m: None)

            self.assertEqual(stats.downloaded, 2)
            self.assertEqual(stats.crc_matched, 1)
            self.assertEqual(stats.ambiguous, 2)
            self.assertTrue((cheats_root / "gb" / "Joe & Mac (USA).cht").is_file())
            self.assertTrue((cheats_root / "gb" / "Adventures of Rocky (USA).cht").is_file())
            amb_stems = sorted(a.job.rom_stem for a in stats.ambiguous_items)
            self.assertEqual(amb_stems, ["Exclusive Game (Japan)", "F-1 Race (World) (Rev A)"])


if __name__ == "__main__":
    unittest.main()
