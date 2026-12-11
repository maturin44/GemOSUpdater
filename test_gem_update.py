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

    @staticmethod
    def _make_zip(entries: dict[str, bytes | str]) -> bytes:
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as zf:
            for name, content in entries.items():
                zf.writestr(name, content)
        return buf.getvalue()

    def _run_install(
        self,
        sd: Path,
        core_id: str,
        payload: bytes,
        filename: str = "core.zip",
        choose_core_fn=None,
    ) -> tuple[bool, list[str]]:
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
            ok = gu.install_or_update_core(remote, None, log_fn=logs.append, choose_core_fn=choose_core_fn)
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

    def test_prompts_with_readme_when_multiple_profiles_match_and_installs_user_choice(self) -> None:
        readme_body = (
            "Choose ONE folder:\n"
            "- cores/Retro-Bub.GG: stock firmware\n"
            "- retrobub-firmware/cores/Retro-Bub.GG: custom firmware with cheats\n"
        )
        zip_bytes = self._make_zip({
            "README.txt": readme_body,
            "BUILD.json": "{}",
            "cores/Retro-Bub.GG/core.json": json.dumps({"metadata": {"id": "Retro-Bub.GG", "version": "0.5.4"}}),
            "cores/Retro-Bub.GG/gg-gamebub_rev4.bit": b"STOCK_BIT",
            "retrobub-firmware/cores/Retro-Bub.GG/core.json": json.dumps({"metadata": {"id": "Retro-Bub.GG", "version": "0.5.4"}}),
            "retrobub-firmware/cores/Retro-Bub.GG/gg-gamebub_rev4.bit": b"CUSTOM_BIT",
            "retrobub-firmware/cores/Retro-Bub.GG/files.json": '{"cheats": true}',
        })
        captured: dict[str, object] = {}

        def _chooser(remote, candidates, staging_dir, readme):
            captured["rel_paths"] = [c.relative_to(staging_dir).as_posix() for c in candidates]
            captured["readme"] = readme
            return candidates[1]

        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            ok, _ = self._run_install(sd, "Retro-Bub.GG", zip_bytes, choose_core_fn=_chooser)
            self.assertTrue(ok)
            self.assertEqual(
                captured["rel_paths"],
                ["cores/Retro-Bub.GG", "retrobub-firmware/cores/Retro-Bub.GG"],
            )
            self.assertEqual(captured["readme"], ("README.txt", readme_body.strip()))
            installed_dir = sd / "cores" / "Retro-Bub.GG"
            self.assertEqual((installed_dir / "gg-gamebub_rev4.bit").read_bytes(), b"CUSTOM_BIT")
            self.assertTrue((installed_dir / "files.json").exists())
            self.assertFalse((installed_dir / "README.txt").exists())

    def test_cancelling_profile_selection_skips_install_and_preserves_existing_core(self) -> None:
        zip_bytes = self._make_zip({
            "README.TXT": "Two profiles",
            "cores/Retro-Bub.GG/core.json": json.dumps({"metadata": {"id": "Retro-Bub.GG"}}),
            "cores/Retro-Bub.GG/gg.bit": b"STOCK",
            "retrobub-firmware/cores/Retro-Bub.GG/core.json": json.dumps({"metadata": {"id": "Retro-Bub.GG"}}),
            "retrobub-firmware/cores/Retro-Bub.GG/gg.bit": b"CUSTOM",
        })
        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            existing = sd / "cores" / "Retro-Bub.GG"
            existing.mkdir(parents=True)
            (existing / "gg.bit").write_bytes(b"ORIGINAL")
            (existing / "core.json").write_text("{}", encoding="utf-8")

            ok, logs = self._run_install(
                sd,
                "Retro-Bub.GG",
                zip_bytes,
                choose_core_fn=lambda _r, _c, _s, _rm: None,
            )
            self.assertFalse(ok)
            self.assertTrue(any("cancelled" in line.lower() for line in logs))
            self.assertEqual((existing / "gg.bit").read_bytes(), b"ORIGINAL")

    def test_does_not_prompt_for_multi_core_zip_with_distinct_core_ids(self) -> None:
        zip_bytes = self._make_zip({
            "INSTALL.txt": "Install instructions",
            "cores/apolkosnik.Minimig/core.json": json.dumps({"metadata": {"id": "apolkosnik.Minimig"}}),
            "cores/apolkosnik.Minimig/minimig.bit": b"MINIMIG",
            "cores/apolkosnik.Minimig040/core.json": json.dumps({"metadata": {"id": "apolkosnik.Minimig040"}}),
            "cores/apolkosnik.Minimig040/minimig040.bit": b"MINIMIG040",
        })
        called = False

        def _unexpected_chooser(*_args):
            nonlocal called
            called = True
            return None

        with tempfile.TemporaryDirectory() as td:
            sd = Path(td)
            ok, _ = self._run_install(sd, "apolkosnik.Minimig040", zip_bytes, choose_core_fn=_unexpected_chooser)
            self.assertTrue(ok)
            self.assertFalse(called)
            self.assertTrue((sd / "cores" / "apolkosnik.Minimig040" / "minimig040.bit").exists())

    def test_find_archive_readme_prefers_root_readme_over_nested_or_install(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "INSTALL.txt").write_text("install text", encoding="utf-8")
            (root / "docs").mkdir()
            (root / "docs" / "README.md").write_text("nested readme", encoding="utf-8")
            (root / "README.TXT").write_text("root readme guidance", encoding="utf-8")
            found = gu._find_archive_readme(root)
            self.assertEqual(found, ("README.TXT", "root readme guidance"))

    def test_cli_profile_chooser_selects_choice_default_and_skip(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            c1 = root / "cores" / "Retro-Bub.GG"
            c2 = root / "retrobub-firmware" / "cores" / "Retro-Bub.GG"
            c1.mkdir(parents=True)
            c2.mkdir(parents=True)
            remote = gu.RemoteCore("Retro-Bub.GG", "Game Gear", "Florin", "0.5.4", "2026-11-25", "")

            with mock.patch("builtins.input", side_effect=["2"]), mock.patch("builtins.print"):
                self.assertEqual(gu._prompt_core_variant_cli(remote, [c1, c2], root, ("README.txt", "guide")), c2)
            with mock.patch("builtins.input", side_effect=[""]), mock.patch("builtins.print"):
                self.assertEqual(gu._prompt_core_variant_cli(remote, [c1, c2], root, None), c1)
            with mock.patch("builtins.input", side_effect=["s"]), mock.patch("builtins.print"):
                self.assertIsNone(gu._prompt_core_variant_cli(remote, [c1, c2], root, None))


if __name__ == "__main__":
    unittest.main()
