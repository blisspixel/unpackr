"""Tests for pure-Python PAR 2.0 index parsing, SFV reading, and dry-run/live-run parity."""

from __future__ import annotations

import hashlib
import struct
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from conftest import bind_app_helpers

import unpackr
from unpackr.core.archive_processor import ArchiveProcessor, Par2Outcome, find_archive_sets
from unpackr.core.config import Config
from unpackr.core.par2_index import PAR2_MAGIC, inspect_par2_folder, read_sfv_files
from unpackr.core.run_report import RunReport
from unpackr.utils.safety import SubprocessMeta

_TYPE_MAIN = b"PAR 2.0\x00Main\x00\x00\x00\x00"
_TYPE_FILEDESC = b"PAR 2.0\x00FileDesc"
_TYPE_UNIFILEN = b"PAR 2.0\x00UniFileN"
_TYPE_RECVSLIC = b"PAR 2.0\x00RecvSlic"


def _pkt(set_id: bytes, pkt_type: bytes, body: bytes) -> bytes:
    assert len(body) % 4 == 0
    pkt_md5 = hashlib.md5(set_id + pkt_type + body, usedforsecurity=False).digest()
    total_len = 64 + len(body)
    return struct.pack("<8sQ16s16s16s", PAR2_MAGIC, total_len, pkt_md5, set_id, pkt_type) + body


def _pad4(data: bytes) -> bytes:
    rem = len(data) % 4
    return data + (b"\x00" * ((4 - rem) % 4))


def _file_desc_body(name: str, data: bytes) -> tuple[bytes, bytes]:
    md5_full = hashlib.md5(data, usedforsecurity=False).digest()
    md5_16k = hashlib.md5(data[: 16 * 1024], usedforsecurity=False).digest()
    length = len(data)
    name_bytes = name.encode("utf-8")
    file_id = hashlib.md5(md5_16k + struct.pack("<Q", length) + name_bytes, usedforsecurity=False).digest()
    body = file_id + md5_full + md5_16k + struct.pack("<Q", length) + _pad4(name_bytes + b"\x00")
    return file_id, body


def _uni_name_body(file_id: bytes, name: str) -> bytes:
    return file_id + _pad4(name.encode("utf-16-le") + b"\x00\x00")


def _main_body(slice_size: int, rec_ids: list[bytes], non_rec_ids: list[bytes] = ()) -> bytes:
    return struct.pack("<QI", slice_size, len(rec_ids)) + b"".join(rec_ids) + b"".join(non_rec_ids)


def _recv_slic_body(exponent: int, slice_bytes: bytes = b"AAAA") -> bytes:
    return struct.pack("<I", exponent) + _pad4(slice_bytes)


def _write_par2_set(
    folder: Path,
    par2_name: str,
    set_id: bytes,
    files: list[tuple[str, bytes]],
    *,
    slice_size: int = 1024,
    exponents: list[int] = (),
    unicode_overrides: dict[str, str] | None = None,
    reverse_order: bool = False,
    duplicate_exponents: bool = False,
    extra_garbage: bytes = b"",
) -> Path:
    fids: list[bytes] = []
    packets: list[bytes] = []
    for name, content in files:
        fid, fbody = _file_desc_body(name, content)
        fids.append(fid)
        packets.append(_pkt(set_id, _TYPE_FILEDESC, fbody))
        if unicode_overrides and name in unicode_overrides:
            packets.append(_pkt(set_id, _TYPE_UNIFILEN, _uni_name_body(fid, unicode_overrides[name])))
    packets.insert(0, _pkt(set_id, _TYPE_MAIN, _main_body(slice_size, fids)))
    for exp in exponents:
        packets.append(_pkt(set_id, _TYPE_RECVSLIC, _recv_slic_body(exp)))
        if duplicate_exponents:
            packets.append(_pkt(set_id, _TYPE_RECVSLIC, _recv_slic_body(exp)))
    if reverse_order:
        packets.reverse()
    out = folder / par2_name
    out.write_bytes(extra_garbage + b"".join(packets))
    return out


class TestPar2IndexAndSfv:
    def test_parses_out_of_order_duplicate_and_unicode_packets(self, tmp_path: Path) -> None:
        p1 = b"A" * 2048
        p2 = b"B" * 2048
        (tmp_path / "show.part1.rar").write_bytes(p1)
        (tmp_path / "Müvie.part2.rar").write_bytes(p2)
        _write_par2_set(
            tmp_path,
            "show.par2",
            b"1" * 16,
            [("show.part1.rar", p1), ("Muvie.part2.rar", p2)],
            slice_size=1024,
            exponents=[0, 1, 2],
            unicode_overrides={"Muvie.part2.rar": "Müvie.part2.rar"},
            reverse_order=True,
            duplicate_exponents=True,
            extra_garbage=b"\x00\xffGARBAGE_PREFIX",
        )

        analysis = inspect_par2_folder(tmp_path)
        assert len(analysis.sets) == 1
        pset = analysis.sets[0]
        assert pset.recovery_blocks == 3  # duplicates collapsed
        assert [e.name for e in pset.files] == ["show.part1.rar", "Müvie.part2.rar"]
        assert analysis.missing_by_set[pset.set_id] == ()
        assert analysis.can_repair_by_set[pset.set_id] is False

    def test_detects_missing_final_volume_and_repairability(self, tmp_path: Path) -> None:
        d1 = b"1" * 1500
        d2 = b"2" * 1500
        d3 = b"3" * 1500
        (tmp_path / "Movie.part1.rar").write_bytes(d1)
        (tmp_path / "Movie.part2.rar").write_bytes(d2)
        _write_par2_set(
            tmp_path,
            "Movie.par2",
            b"2" * 16,
            [("Movie.part1.rar", d1), ("Movie.part2.rar", d2), ("Movie.part3.rar", d3)],
            slice_size=1024,
            exponents=[0, 1],  # ceil(1500/1024) == 2 blocks needed -> repairable
        )

        analysis = inspect_par2_folder(tmp_path)
        [aset] = find_archive_sets(tmp_path, par2_analysis=analysis)
        assert aset.missing == ["Movie.part3.rar"]
        assert analysis.needed_blocks_by_set[b"2" * 16] == 2
        assert analysis.can_repair_by_set[b"2" * 16] is True

    def test_sfv_detects_missing_final_volume_and_respects_planned_renames(self, tmp_path: Path) -> None:
        d1 = b"X" * 2048
        d2 = b"Y" * 2048
        (tmp_path / "Film.7z.001").write_bytes(d1)
        obf = tmp_path / "deadbeef99"
        obf.write_bytes(d2)
        (tmp_path / "Film.sfv").write_text(
            "; comment line\n"
            "Film.7z.001 12345678\n"
            "Film.7z.002 abcdef01\n"
            "Film.7z.003 fedcba98\n"
            "../evil.7z.004 11111111\n"
            "badlinewithoutcrc\n",
            encoding="utf-8",
        )
        _write_par2_set(
            tmp_path,
            "Film.par2",
            b"3" * 16,
            [("Film.7z.001", d1), ("Film.7z.002", d2)],
            slice_size=1024,
        )

        analysis = inspect_par2_folder(tmp_path, unrecognised=[obf])
        sfv = read_sfv_files(tmp_path)
        assert sfv == {"Film.7z.001", "Film.7z.002", "Film.7z.003"}
        # Film.7z.002 is already accounted for by obf -> Film.7z.002, so only 003 is missing!
        [aset] = find_archive_sets(tmp_path, par2_analysis=analysis, sfv_names=sfv)
        assert aset.missing == ["Film.7z.003"]

    def test_rejects_unsafe_filenames_and_survives_fuzzed_packets(self, tmp_path: Path) -> None:
        fid_bad, _ = _file_desc_body("../escape.rar", b"123")
        raw_bad_pkt = _pkt(
            b"4" * 16,
            _TYPE_FILEDESC,
            fid_bad + b"\x00" * 32 + struct.pack("<Q", 3) + _pad4(b"../escape.rar\x00"),
        )
        main_pkt = _pkt(b"4" * 16, _TYPE_MAIN, _main_body(1024, [fid_bad]))
        # Append corrupted packet lengths, invalid MD5, truncated tail
        corrupt_hdr = struct.pack("<8sQ16s16s16s", PAR2_MAGIC, 999999999, b"0" * 16, b"4" * 16, _TYPE_RECVSLIC)
        tiny_hdr = struct.pack("<8sQ16s16s16s", PAR2_MAGIC, 63, b"0" * 16, b"4" * 16, _TYPE_RECVSLIC)
        (tmp_path / "broken.par2").write_bytes(main_pkt + raw_bad_pkt + corrupt_hdr + tiny_hdr + b"tail")

        analysis = inspect_par2_folder(tmp_path)
        assert analysis.sets == ()

    def test_multi_set_narrows_candidates_and_falls_back_on_unknown_file(self, tmp_path: Path) -> None:
        a_data = b"AAAA" * 5000
        b_data = b"BBBB" * 5000
        (tmp_path / "obf_a").write_bytes(a_data)
        (tmp_path / "obf_b").write_bytes(b_data)
        _write_par2_set(tmp_path, "set_a.par2", b"A" * 16, [("Alpha.rar", a_data)], slice_size=1024)
        _write_par2_set(tmp_path, "set_b.par2", b"B" * 16, [("Bravo.rar", b_data)], slice_size=1024)

        mock_sys = Mock()
        mock_sys.get_tool_command.return_value = ["par2"]
        proc = ArchiveProcessor(Config())
        proc.system_check = mock_sys

        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_kwargs: object) -> tuple[bool, str, str, int]:
            calls.append(cmd)
            return True, "All files are correct, repair is not required.", "", 0

        with (
            patch("unpackr.core.archive_processor.SubprocessSafety.run_with_timeout", side_effect=fake_run),
            patch(
                "unpackr.core.archive_processor.SubprocessSafety.get_last_meta",
                return_value=SubprocessMeta(end_reason="normal", duration_s=0.1, max_idle_s=0.0, returncode=0),
            ),
        ):
            assert proc.process_par2_files(tmp_path) is True

        assert len(calls) == 2
        assert calls[0] == ["par2", "r", "--", "set_a.par2", "obf_a"]
        assert calls[1] == ["par2", "r", "--", "set_b.par2", "obf_b"]

        # Add an unidentifiable mystery file (different size/MD5) -> must fall back to "*".
        (tmp_path / "mystery.bin").write_bytes(b"UNKNOWN" * 300)
        calls.clear()
        with (
            patch("unpackr.core.archive_processor.SubprocessSafety.run_with_timeout", side_effect=fake_run),
            patch(
                "unpackr.core.archive_processor.SubprocessSafety.get_last_meta",
                return_value=SubprocessMeta(end_reason="normal", duration_s=0.1, max_idle_s=0.0, returncode=0),
            ),
        ):
            assert proc.process_par2_files(tmp_path) is True

        assert all(c[-1] == "*" for c in calls)

    def test_dry_run_finish_par2_reports_exact_planned_rename_target(self, tmp_path: Path) -> None:
        d1 = b"Z" * 20480
        obf = tmp_path / "1eae7cc1898a"
        obf.write_bytes(d1)
        _write_par2_set(tmp_path, "Show.par2", b"5" * 16, [("Show.part01.rar", d1)], slice_size=1024)

        held: dict[str, str] = {}
        report = RunReport(tmp_path)
        app = SimpleNamespace(
            dry_run=True,
            config=Config(),
            report=report,
            file_handler=SimpleNamespace(hold_paths=lambda paths, reason: held.update({p.name: reason for p in paths})),
            archive_processor=SimpleNamespace(remove_par2_files=Mock()),
        )
        bind_app_helpers(app)

        keep = unpackr.UnpackrApp._finish_par2(
            app, tmp_path, Par2Outcome("verified", "par2_verified", "dry run"), False, False
        )
        assert keep is True
        assert held == {"Show.par2": "par2_rename_pending", "1eae7cc1898a": "par2_rename_pending"}
        assert any(r.action == "kept" and "1eae7cc1898a -> Show.part01.rar" in r.detail for r in report.items())

    def test_dry_run_matches_live_run_with_par2_rebuild(self, tmp_path: Path) -> None:
        """Missing final volume with sufficient PAR2 blocks predicts repair in dry-run (not delete)."""
        v1 = b"V1" * 1024
        v2 = b"V2" * 1024
        (tmp_path / "Movie.7z.001").write_bytes(v1)
        _write_par2_set(
            tmp_path,
            "Movie.par2",
            b"6" * 16,
            [("Movie.7z.001", v1), ("Movie.7z.002", v2)],
            slice_size=1024,
            exponents=[0, 1],
        )

        mock_sys = Mock()
        mock_sys.get_tool_command.return_value = ["par2"]
        proc = ArchiveProcessor(Config())
        proc.system_check = mock_sys

        analysis = inspect_par2_folder(tmp_path)
        [aset] = find_archive_sets(tmp_path, par2_analysis=analysis)
        dry_outcome = proc.preflight_set(aset, tmp_path, par2_analysis=analysis)
        assert dry_outcome is not None
        assert dry_outcome.status == "held"
        assert dry_outcome.reason_code == "par2_repair_expected"

        # Without sufficient recovery blocks -> both dry-run and live-run classify archive_volume_missing.
        unrepairable_dir = tmp_path / "unrepairable"
        unrepairable_dir.mkdir()
        (unrepairable_dir / "Bad.7z.001").write_bytes(v1)
        _write_par2_set(
            unrepairable_dir,
            "Bad.par2",
            b"7" * 16,
            [("Bad.7z.001", v1), ("Bad.7z.002", v2)],
            slice_size=1024,
            exponents=[],
        )
        u_analysis = inspect_par2_folder(unrepairable_dir)
        [u_aset] = find_archive_sets(unrepairable_dir, par2_analysis=u_analysis)
        u_dry = proc.preflight_set(u_aset, unrepairable_dir, par2_analysis=u_analysis)
        assert u_dry is not None
        assert u_dry.status == "held"
        assert u_dry.reason_code == "archive_volume_missing"
        assert u_dry.evidence is not None and u_dry.evidence.is_positive_damage

    def test_refuses_symlinked_subdirectory_member(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside"
        outside.mkdir()
        (outside / "secret.rar").write_bytes(b"SECRET" * 100)
        folder = tmp_path / "rel"
        inside = folder / "real_dir"
        inside.mkdir(parents=True)
        (inside / "inner.rar").write_bytes(b"INSIDE" * 100)
        try:
            (folder / "escape").symlink_to(outside, target_is_directory=True)
            (folder / "sublink").symlink_to(inside, target_is_directory=True)
        except OSError, NotImplementedError:
            import pytest

            pytest.skip("symlinks unavailable in this environment")
        _write_par2_set(
            folder,
            "s.par2",
            b"8" * 16,
            [("escape/secret.rar", b"SECRET" * 100), ("sublink/inner.rar", b"INSIDE" * 100)],
            slice_size=1024,
        )
        analysis = inspect_par2_folder(folder)
        assert analysis.missing_by_set[b"8" * 16] == ("sublink/inner.rar",)
        assert all("secret.rar" not in e.name for e in analysis.sets[0].files)

    def test_non_recovery_file_missing_does_not_inflate_needed_blocks(self, tmp_path: Path) -> None:
        d1 = b"A" * 1024
        d_extra = b"E" * 4096
        (tmp_path / "Movie.rar").write_bytes(d1)
        fid1, fb1 = _file_desc_body("Movie.rar", d1)
        fid_nrec, fb_nrec = _file_desc_body("bonus.nfo", d_extra)
        pkt = (
            _pkt(b"9" * 16, _TYPE_MAIN, _main_body(1024, [fid1], [fid_nrec]))
            + _pkt(b"9" * 16, _TYPE_FILEDESC, fb1)
            + _pkt(b"9" * 16, _TYPE_FILEDESC, fb_nrec)
            + _pkt(b"9" * 16, _TYPE_RECVSLIC, _recv_slic_body(0))
        )
        (tmp_path / "m.par2").write_bytes(pkt)
        analysis = inspect_par2_folder(tmp_path)
        assert analysis.missing_by_set[b"9" * 16] == ()
        assert analysis.needed_blocks_by_set[b"9" * 16] == 0

    def test_par2_runner_avoids_wildcard_when_symlink_present(self, tmp_path: Path) -> None:
        outside = tmp_path / "outside.bin"
        outside.write_bytes(b"Z" * 100)
        folder = tmp_path / "rel"
        folder.mkdir()
        (folder / "m.par2").write_bytes(b"x")
        (folder / "real.rar").write_bytes(b"r")
        try:
            (folder / "trap.rar").symlink_to(outside)
        except OSError, NotImplementedError:
            import pytest

            pytest.skip("symlinks unavailable")
        mock_sys = Mock()
        mock_sys.get_tool_command.return_value = ["par2"]
        proc = ArchiveProcessor(Config())
        proc.system_check = mock_sys
        calls: list[list[str]] = []

        def fake_run(cmd: list[str], **_k):
            calls.append(cmd)
            return True, "All files are correct", "", 0

        with (
            patch("unpackr.core.archive_processor.SubprocessSafety.run_with_timeout", side_effect=fake_run),
            patch(
                "unpackr.core.archive_processor.SubprocessSafety.get_last_meta",
                return_value=SubprocessMeta(end_reason="normal", duration_s=0.1, max_idle_s=0.0, returncode=0),
            ),
        ):
            assert proc.process_par2_files(folder) is True
        assert calls and "*" not in calls[0]
        assert "trap.rar" not in calls[0]
        assert "real.rar" in calls[0]
