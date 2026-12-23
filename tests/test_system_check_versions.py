from unpackr.utils.system_check import SystemCheck


def test_version_helpers_and_formatting():
    checker = SystemCheck()
    assert checker._extract_version_tuple("7-Zip 24.09 (x64)") == (24, 9, 0)
    assert checker._extract_version_tuple("ffmpeg version 6.1-full_build") == (6, 1, 0)
    assert checker._extract_version_tuple("none") is None

    assert checker._is_version_at_least((22, 0, 0), (22, 0))
    assert not checker._is_version_at_least((0, 7, 0), (0, 8, 1))
    assert checker._format_version((22, 0, 0)) == "22.0"
    assert checker._format_version((0, 8, 1)) == "0.8.1"


def test_evaluate_tool_version_paths(monkeypatch):
    checker = SystemCheck()
    monkeypatch.setattr(checker, "_get_tool_version", lambda key: (99, 0, 0))
    ok, msg = checker._evaluate_tool_version("7z")
    assert ok is True
    assert msg == "99.0"

    monkeypatch.setattr(checker, "_get_tool_version", lambda key: (0, 7, 0))
    ok, msg = checker._evaluate_tool_version("par2")
    assert ok is False
    assert "need 0.8.1+" in msg

    monkeypatch.setattr(checker, "_get_tool_version", lambda key: None)
    ok, msg = checker._evaluate_tool_version("ffmpeg")
    assert ok is True
    assert msg == "version unknown"


def test_check_tool_rejects_crash_exit_codes_and_uses_par2_upper_v(monkeypatch):
    from subprocess import CompletedProcess

    checker = SystemCheck()
    monkeypatch.setattr("unpackr.utils.system_check.safe_which", lambda name: f"/usr/bin/{name}")

    calls: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        calls.append(cmd)
        if cmd[0].endswith("par2"):
            return CompletedProcess(cmd, 0, stdout="par2cmdline version 0.8.1\n", stderr="")
        return CompletedProcess(cmd, -11, stdout="", stderr="segfault")

    monkeypatch.setattr("unpackr.utils.system_check.subprocess.run", fake_run)

    assert checker.check_tool("ffmpeg") is False
    ver = checker._get_tool_version("par2")
    assert ver == (0, 8, 1)
    assert calls[-1][-1] == "-V"


def test_sevenzip_25_01_floor_and_allow_legacy_override(monkeypatch):
    checker = SystemCheck()
    monkeypatch.setattr(checker, "_get_tool_version", lambda _key: (23, 1, 0))
    ok, msg = checker._evaluate_tool_version("7z")
    assert ok is False
    assert "need 25.1+" in msg

    legacy_checker = SystemCheck(config={"allow_legacy_7z": True})
    monkeypatch.setattr(legacy_checker, "_get_tool_version", lambda _key: (23, 1, 0))
    ok_legacy, msg_legacy = legacy_checker._evaluate_tool_version("7z")
    assert ok_legacy is True
    assert "legacy override" in msg_legacy

    monkeypatch.setattr(legacy_checker, "_get_tool_version", lambda _key: (21, 7, 0))
    ok_too_old, _ = legacy_checker._evaluate_tool_version("7z")
    assert ok_too_old is False
