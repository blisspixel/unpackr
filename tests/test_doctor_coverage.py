"""Coverage-focused tests for unpackr doctor diagnostics."""

import builtins
import json
import types

import pytest

import unpackr.doctor as doctor


@pytest.fixture
def doc():
    return doctor.UnpackrDoctor()


def test_check_dependencies_missing_package(monkeypatch, doc, capsys):
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "psutil":
            raise ImportError("missing")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(doctor, "__import__", fake_import, raising=False)
    doc.check_dependencies()
    out = capsys.readouterr().out
    assert "Missing: psutil" in out
    assert any("Missing packages" in i for i in doc.issues)


def test_check_config_file_missing_and_invalid_json(monkeypatch, doc, capsys, tmp_path):
    base = tmp_path / "repo"
    cfg_dir = base / "config_files"
    cfg_dir.mkdir(parents=True)

    monkeypatch.setattr(doctor, "bundled_config_dir", lambda: cfg_dir)
    doc.check_config_file()
    out = capsys.readouterr().out
    assert "Config file not found" in out

    (cfg_dir / "config.json").write_text("{bad json", encoding="utf-8")
    doc.issues = []
    doc.check_config_file()
    out = capsys.readouterr().out
    assert "Invalid JSON" in out
    assert "Config file has invalid JSON" in doc.issues


def test_check_config_file_valid_with_missing_keys_warns(monkeypatch, doc, capsys, tmp_path):
    base = tmp_path / "repo"
    cfg_dir = base / "config_files"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.json").write_text(json.dumps({"tool_paths": {}}), encoding="utf-8")
    monkeypatch.setattr(doctor, "bundled_config_dir", lambda: cfg_dir)

    doc.check_config_file()
    out = capsys.readouterr().out
    assert "Missing keys" in out
    assert any("Config missing keys" in w for w in doc.warnings)


def test_check_config_file_rejects_non_object(monkeypatch, doc, capsys, tmp_path):
    config_path = tmp_path / "config.json"
    config_path.write_text("[]", encoding="utf-8")
    doc.config_path = config_path

    doc.check_config_file()

    assert "Config must contain a JSON object" in capsys.readouterr().out
    assert "Config file must contain a JSON object" in doc.issues


def test_check_external_tools_paths(monkeypatch, doc, capsys, tmp_path):
    base = tmp_path / "repo"
    cfg_dir = base / "config_files"
    cfg_dir.mkdir(parents=True)
    (cfg_dir / "config.json").write_text(
        json.dumps({"tool_paths": {"7z": ["7z"], "par2": ["par2"], "ffmpeg": ["ffmpeg"]}}),
        encoding="utf-8",
    )
    monkeypatch.setattr(doctor, "bundled_config_dir", lambda: cfg_dir)

    def fake_check_tool(tool_name, commands, critical=True):
        if tool_name == "7z":
            return True, "7z"
        if tool_name == "par2":
            return False, None
        return False, None

    monkeypatch.setattr(doc, "check_tool", fake_check_tool)
    doc.check_external_tools()
    out = capsys.readouterr().out
    assert "7-Zip" in out
    assert any("par2cmdline not found" in w for w in doc.warnings)
    assert any("ffmpeg not found" in w for w in doc.warnings)


def test_check_write_permissions_failure(monkeypatch, doc, capsys):
    def fail_temp_file(*args, **kwargs):
        raise PermissionError("denied")

    monkeypatch.setattr(doctor.tempfile, "NamedTemporaryFile", fail_temp_file)
    doc.check_write_permissions()
    out = capsys.readouterr().out
    assert "Cannot write" in out
    assert any("No write permissions" in i for i in doc.issues)


def test_check_disk_space_branches(monkeypatch, doc, capsys):
    fake_shutil = types.SimpleNamespace(disk_usage=lambda _: (100, 10, 11 * (2**30)))
    monkeypatch.setitem(__import__("sys").modules, "shutil", fake_shutil)
    doc.check_disk_space()
    out = capsys.readouterr().out
    assert "11 GiB available" in out

    fake_shutil.disk_usage = lambda _: (100, 10, 6 * (2**30))
    doc.warnings = []
    doc.check_disk_space()
    assert any("Only 6 GiB free" in w for w in doc.warnings)

    fake_shutil.disk_usage = lambda _: (100, 10, 4 * (2**30))
    doc.issues = []
    doc.check_disk_space()
    assert any("Only 4 GiB free" in i for i in doc.issues)


def test_check_comments_file_variants(monkeypatch, doc, capsys, tmp_path):
    base = tmp_path / "repo"
    cfg_dir = base / "config_files"
    cfg_dir.mkdir(parents=True)
    monkeypatch.setattr(doctor, "bundled_config_dir", lambda: cfg_dir)

    doc.check_comments_file()
    assert doc.warnings == []
    assert capsys.readouterr().out == ""

    (cfg_dir / "comments.json").write_text(json.dumps({"comments": ["a", "b"]}), encoding="utf-8")
    doc.warnings = []
    doc.passed = []
    doc.check_comments_file()
    assert capsys.readouterr().out == ""
    assert "Easter egg comments" not in doc.passed

    (cfg_dir / "comments.json").write_text("{bad", encoding="utf-8")
    doc.warnings = []
    doc.check_comments_file()
    assert doc.warnings == []


def test_check_core_modules_missing(monkeypatch, doc, capsys):
    real_import = builtins.__import__

    def fake_import(name, *args, **kwargs):
        if name == "unpackr.core.video_processor":
            raise ImportError("missing")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(doctor, "__import__", fake_import, raising=False)
    doc.check_core_modules()
    out = capsys.readouterr().out
    assert "Missing:" in out
    assert any("Missing modules:" in i for i in doc.issues)


def test_check_log_directory_failure(monkeypatch, doc, capsys):
    def patched_mkdir(self, *args, **kwargs):
        raise OSError("nope")

    monkeypatch.setattr(doctor.Path, "mkdir", patched_mkdir)
    doc.check_log_directory()
    out = capsys.readouterr().out
    assert "Cannot create" in out
    assert any("Cannot create log directory" in i for i in doc.issues)


def test_check_running_processes_windows_conflicts(monkeypatch, doc, capsys):
    monkeypatch.setattr(doctor, "detect_running_helpers", lambda labels=None: ["7-Zip", "par2"])
    monkeypatch.setattr(doctor, "platform_label", lambda: "Windows")
    doc.check_running_processes()
    out = capsys.readouterr().out
    assert "Running on Windows: 7-Zip, par2" in out


def test_print_summary_and_run(monkeypatch, doc, capsys):
    doc.passed = ["A", "B"]
    doc.warnings = ["W1"]
    doc.issues = ["I1"]
    doc.print_summary()
    out = capsys.readouterr().out
    assert "Summary" in out
    assert "BLOCKED" in out
    assert "Critical Issues" in out

    ordered = []
    for name in [
        "print_header",
        "check_python_version",
        "check_dependencies",
        "check_config_file",
        "check_external_tools",
        "check_write_permissions",
        "check_filesystem_quirks",
        "check_disk_space",
        "check_comments_file",
        "check_core_modules",
        "check_log_directory",
        "check_running_processes",
        "print_summary",
    ]:
        monkeypatch.setattr(doc, name, lambda n=name: ordered.append(n))

    doc.issues = []
    assert doc.run() == 0
    assert ordered[0] == "print_header"
    assert ordered[-1] == "print_summary"


def test_doctor_destination_probes_and_unknown_config_warnings(tmp_path, monkeypatch, capsys):
    import sys

    from unpackr import doctor as doctor_mod

    src = tmp_path / "src"
    dst = tmp_path / "dst_parent" / "new_dest"
    src.mkdir()
    dst.parent.mkdir()
    cfg = tmp_path / "config.json"
    cfg.write_text(
        json.dumps(
            {
                "tool_paths": {"7z": ["7z"], "par2": ["par2"], "ffmpeg": ["ffmpeg"]},
                "video_extensions": [".mkv"],
                "removable_extensions": [".nfo"],
                "settle_minutes": 5,
                "video_extnsions": [".mp4"],
            }
        ),
        encoding="utf-8",
    )

    doc = doctor_mod.UnpackrDoctor(config_path=cfg, source=src, destination=dst)
    targets = doc._target_paths()
    assert ("source", src) in targets
    assert ("destination", dst.parent) in targets

    doc.check_config_file()
    doc.check_write_permissions()
    assert any("settle_minutes" in w for w in doc.warnings)
    assert any("video_extensions" in w for w in doc.warnings)
    assert "Write permissions" in doc.passed
    out = capsys.readouterr().out
    assert "Can write to source, destination" in out

    # Main --destination --json path should expose both source & destination checks.
    monkeypatch.setattr(sys, "argv", ["unpackr-doctor", "-c", str(cfg), "-s", str(src), "-d", str(dst), "--json"])
    monkeypatch.setattr(doctor_mod.UnpackrDoctor, "run", lambda self: self.check_config_file() or 0)
    with pytest.raises(SystemExit) as exc:
        doctor_mod.main()
    assert exc.value.code == 0
    payload = json.loads(capsys.readouterr().out)
    assert any("settle_minutes" in w for w in payload["warnings"])
