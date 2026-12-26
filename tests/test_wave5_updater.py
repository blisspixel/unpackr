"""Regression tests for Wave 5: unpackr update --check / update and release artifacts (#51)."""

from __future__ import annotations

import hashlib
import io
import json
import zipfile
from pathlib import Path

import pytest

from unpackr.utils.cli_subcommands import SUBCOMMANDS, run_subcommand
from unpackr.utils.updater import (
    LATEST_RELEASE_URL,
    UpdateError,
    _validate_https_url,
    detect_install_method,
    install_command_for,
    is_newer_version,
    parse_sha256_for_file,
    run_update,
)


def _make_wheel_bytes(version: str = "1.9.0", name: str = "unpackr") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            f"{name}-{version}.dist-info/METADATA", f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n"
        )
        zf.writestr(f"{name}/__init__.py", "")
    return buf.getvalue()


def _release_payload(
    *,
    tag: str = "v1.9.0",
    wheel_bytes: bytes | None = None,
    checksum_override: str | None = None,
    include_checksum_asset: bool = True,
    api_digest: str | None = None,
) -> tuple[bytes, dict[str, bytes]]:
    ver = tag.lstrip("v")
    if wheel_bytes is None:
        wheel_bytes = _make_wheel_bytes(ver)
    wheel_name = f"unpackr-{ver}-py3-none-any.whl"
    wheel_url = f"https://github.com/blisspixel/unpackr/releases/download/{tag}/{wheel_name}"
    sums_url = f"https://github.com/blisspixel/unpackr/releases/download/{tag}/SHA256SUMS.txt"
    digest = checksum_override or hashlib.sha256(wheel_bytes).hexdigest()
    sums_bytes = f"{digest}  {wheel_name}\n".encode()

    assets: list[dict[str, object]] = [
        {
            "name": wheel_name,
            "browser_download_url": wheel_url,
            **({"digest": api_digest} if api_digest is not None else {}),
        }
    ]
    files = {wheel_url: wheel_bytes}
    if include_checksum_asset:
        assets.append({"name": "SHA256SUMS.txt", "browser_download_url": sums_url})
        files[sums_url] = sums_bytes

    payload = json.dumps(
        {
            "tag_name": tag,
            "html_url": f"https://github.com/blisspixel/unpackr/releases/tag/{tag}",
            "assets": assets,
        }
    ).encode("utf-8")
    files[LATEST_RELEASE_URL] = payload
    return payload, files


class TestUpdaterCore:
    def test_version_comparison_and_sha256_parsing(self):
        assert is_newer_version("1.8.0", "1.7.0") is True
        assert is_newer_version("v1.8.0", "1.8.0") is False
        assert is_newer_version("1.7.0", "1.8.0") is False

        h = "a" * 64
        assert parse_sha256_for_file(f"{h}  unpackr-1.8.0-py3-none-any.whl\n", "unpackr-1.8.0-py3-none-any.whl") == h
        assert parse_sha256_for_file(f"{h}\n", "unpackr-1.8.0-py3-none-any.whl") == h
        assert (
            parse_sha256_for_file("not-a-hash  unpackr-1.8.0-py3-none-any.whl\n", "unpackr-1.8.0-py3-none-any.whl")
            is None
        )

    def test_url_validation_rejects_non_https_and_untrusted_hosts(self):
        assert _validate_https_url(LATEST_RELEASE_URL) == LATEST_RELEASE_URL
        with pytest.raises(UpdateError):
            _validate_https_url("http://api.github.com/repos/blisspixel/unpackr/releases/latest")
        with pytest.raises(UpdateError):
            _validate_https_url("file:///etc/passwd")
        with pytest.raises(UpdateError):
            _validate_https_url("https://evil.example.com/unpackr.whl")

    def test_detect_install_method_identifies_uv_pipx_source_and_pip(self, tmp_path, monkeypatch):
        # Running from this repo checkout detects "source".
        assert detect_install_method() == "source"

        # Simulate non-editable installed wheel in uv, pipx, and standard venv prefixes.
        monkeypatch.setattr(
            "unpackr.utils.updater.importlib.metadata.distribution",
            lambda _n: (_ for _ in ()).throw(__import__("importlib.metadata").metadata.PackageNotFoundError("unpackr")),
        )
        fake_mod = tmp_path / "site-packages" / "unpackr" / "utils" / "updater.py"
        fake_mod.parent.mkdir(parents=True)
        fake_mod.write_text("# mod")

        uv_prefix = tmp_path / "uv" / "tools" / "unpackr"
        pipx_prefix = tmp_path / "pipx" / "venvs" / "unpackr"
        venv_prefix = tmp_path / "myenv"
        assert detect_install_method(prefix=uv_prefix, module_file=fake_mod) == "uv"
        assert detect_install_method(prefix=pipx_prefix, module_file=fake_mod) == "pipx"
        assert detect_install_method(prefix=venv_prefix, module_file=fake_mod) == "pip"

    def test_install_command_for_managers(self, tmp_path, monkeypatch):
        whl = tmp_path / "unpackr-1.9.0-py3-none-any.whl"
        monkeypatch.setattr("unpackr.utils.updater.shutil.which", lambda name: f"/usr/bin/{name}")
        assert install_command_for("uv", whl) == ["/usr/bin/uv", "tool", "install", "--force", str(whl)]
        assert install_command_for("pipx", whl) == ["/usr/bin/pipx", "install", "--force", str(whl)]
        pip_cmd = install_command_for("pip", whl)
        assert pip_cmd[1:] == ["-m", "pip", "install", "--upgrade", str(whl)]


class TestUpdateCommandFlows:
    def test_already_current_makes_single_request_and_exits_zero(self):
        _, files = _release_payload(tag="v1.8.0")
        calls: list[str] = []
        lines: list[str] = []

        rc = run_update(
            check_only=False,
            current_version="1.8.0",
            fetcher=lambda url, _acc: calls.append(url) or files[url],
            install_method="uv",
            write=lines.append,
        )
        assert rc == 0
        assert calls == [LATEST_RELEASE_URL]
        text = "\n".join(lines)
        assert "1.8.0" in text
        assert "already up to date" in text
        assert "https://github.com/blisspixel/unpackr/releases/tag/v1.8.0" in text

    def test_check_only_reports_available_update_without_downloading_wheel(self):
        _, files = _release_payload(tag="v1.9.0")
        calls: list[str] = []
        lines: list[str] = []

        rc = run_update(
            check_only=True,
            current_version="1.7.0",
            fetcher=lambda url, _acc: calls.append(url) or files[url],
            install_method="uv",
            write=lines.append,
        )
        assert rc == 0
        assert calls == [LATEST_RELEASE_URL]
        text = "\n".join(lines)
        assert "1.7.0" in text
        assert "v1.9.0" in text
        assert "https://github.com/blisspixel/unpackr/releases/tag/v1.9.0" in text

    def test_source_checkout_prints_guidance_and_never_runs_installer(self):
        _, files = _release_payload(tag="v1.9.0")
        installed: list[list[str]] = []
        lines: list[str] = []

        rc = run_update(
            check_only=False,
            current_version="1.7.0",
            fetcher=lambda url, _acc: files[url],
            install_method="source",
            installer=lambda cmd: installed.append(cmd) or 0,
            write=lines.append,
        )
        assert rc == 0
        assert installed == []
        assert "source checkout" in "\n".join(lines).lower()

    def test_cancelled_install_does_not_download_or_modify_install(self):
        _, files = _release_payload(tag="v1.9.0")
        calls: list[str] = []
        installed: list[list[str]] = []
        lines: list[str] = []

        rc = run_update(
            check_only=False,
            current_version="1.7.0",
            fetcher=lambda url, _acc: calls.append(url) or files[url],
            confirm=lambda _q: False,
            install_method="uv",
            installer=lambda cmd: installed.append(cmd) or 0,
            write=lines.append,
        )
        assert rc == 0
        assert calls == [LATEST_RELEASE_URL]
        assert installed == []
        assert "cancelled" in "\n".join(lines).lower()

    def test_verified_install_succeeds_with_sha256_and_api_digest(self, monkeypatch):
        wheel_bytes = _make_wheel_bytes("1.9.0")
        good_digest = "sha256:" + hashlib.sha256(wheel_bytes).hexdigest()
        _, files = _release_payload(tag="v1.9.0", wheel_bytes=wheel_bytes, api_digest=good_digest)
        installed: list[list[str]] = []
        lines: list[str] = []
        monkeypatch.setattr("unpackr.utils.updater.shutil.which", lambda name: f"/usr/bin/{name}")

        rc = run_update(
            check_only=False,
            current_version="1.7.0",
            fetcher=lambda url, _acc: files[url],
            confirm=lambda _q: True,
            install_method="uv",
            installer=lambda cmd: installed.append(cmd) or 0,
            write=lines.append,
        )
        assert rc == 0
        assert len(installed) == 1
        assert installed[0][:4] == ["/usr/bin/uv", "tool", "install", "--force"]
        assert installed[0][4].endswith("unpackr-1.9.0-py3-none-any.whl")
        assert "Verified and installed" in "\n".join(lines)

    @pytest.mark.parametrize("extra", ["Name: other", "Version: 2.0.0", "other-package"])
    def test_ambiguous_wheel_identity_aborts_before_install(self, extra):
        buf = io.BytesIO()
        metadata = "Metadata-Version: 2.1\nName: unpackr\nVersion: 1.9.0\n"
        with zipfile.ZipFile(buf, "w") as zf:
            if extra == "other-package":
                zf.writestr("unpackr-1.9.0.dist-info/METADATA", metadata)
                zf.writestr("other-1.9.0.dist-info/METADATA", metadata.replace("unpackr", "other"))
            else:
                zf.writestr("unpackr-1.9.0.dist-info/METADATA", f"{metadata}{extra}\n")
        _, files = _release_payload(wheel_bytes=buf.getvalue())
        lines: list[str] = []
        rc = run_update(
            check_only=False,
            current_version="1.7.0",
            fetcher=lambda url, _acc: files[url],
            confirm=lambda _q: True,
            install_method="pip",
            installer=lambda cmd: pytest.fail("ambiguous wheel reached installer"),
            write=lines.append,
        )
        assert rc == 1
        assert "METADATA" in "\n".join(lines)

    def test_failed_checksum_verification_aborts_without_installing(self):
        _, files = _release_payload(tag="v1.9.0", checksum_override="0" * 64)
        installed: list[list[str]] = []
        lines: list[str] = []

        rc = run_update(
            check_only=False,
            current_version="1.7.0",
            fetcher=lambda url, _acc: files[url],
            confirm=lambda _q: True,
            install_method="pip",
            installer=lambda cmd: installed.append(cmd) or 0,
            write=lines.append,
        )
        assert rc == 1
        assert installed == []
        assert "SHA-256 verification failed" in "\n".join(lines)

    def test_missing_checksum_and_digest_refuses_unverified_install(self):
        _, files = _release_payload(tag="v1.9.0", include_checksum_asset=False, api_digest=None)
        installed: list[list[str]] = []
        lines: list[str] = []

        rc = run_update(
            check_only=False,
            current_version="1.7.0",
            fetcher=lambda url, _acc: files[url],
            confirm=lambda _q: True,
            install_method="pip",
            installer=lambda cmd: installed.append(cmd) or 0,
            write=lines.append,
        )
        assert rc == 1
        assert installed == []
        assert "refusing unverified install" in "\n".join(lines)

    def test_subcommand_routes_update_check_json(self, monkeypatch, capsys):
        assert "update" in SUBCOMMANDS
        _, files = _release_payload(tag="v9.9.9")
        monkeypatch.setattr("unpackr.utils.updater._https_get_bytes", lambda url, **_k: files[url])
        rc = run_subcommand(["update", "--check", "--json"])
        assert rc == 0
        data = json.loads(capsys.readouterr().out)
        assert data["latest_tag"] == "v9.9.9"
        assert data["update_available"] is True
        assert data["release_notes_url"].endswith("/releases/tag/v9.9.9")

    def test_install_command_uses_safe_which_ignoring_cwd(self, tmp_path, monkeypatch):
        cwd_uv = tmp_path / ("uv.exe" if __import__("os").name == "nt" else "uv")
        cwd_uv.write_text("hijack", encoding="utf-8")
        monkeypatch.chdir(tmp_path)
        monkeypatch.setenv("PATH", "")
        with pytest.raises(UpdateError, match="uv was not found"):
            install_command_for("uv", tmp_path / "unpackr-1.9.0-py3-none-any.whl")

    def test_url_traversal_and_wheel_security_checks(self, tmp_path, monkeypatch):
        import io
        import urllib.error
        import zipfile
        from unpackr.utils.updater import _TrustedRedirectHandler, _https_get_bytes, verify_wheel_archive

        with pytest.raises(UpdateError, match="traversal"):
            _validate_https_url("https://github.com/blisspixel/unpackr/releases/%2e%2e/other/evil.whl")
        with pytest.raises(UpdateError, match="traversal"):
            _validate_https_url("https://github.com/blisspixel/unpackr/releases/a\\b")

        # Symlink member inside wheel is rejected
        sym_whl = tmp_path / "sym-1.9.0-py3-none-any.whl"
        with zipfile.ZipFile(sym_whl, "w") as zf:
            zi = zipfile.ZipInfo("unpackr/evil.py")
            zi.create_system = 3
            zi.external_attr = 0o120777 << 16
            zf.writestr(zi, "../outside")
            zf.writestr("unpackr-1.9.0.dist-info/METADATA", "Metadata-Version: 2.1\nName: unpackr\nVersion: 1.9.0\n")
        with pytest.raises(UpdateError, match="symlink member"):
            verify_wheel_archive(sym_whl, "1.9.0")

        # Body lines inside METADATA description cannot spoof Version header
        spoof_whl = tmp_path / "spoof-1.9.0-py3-none-any.whl"
        with zipfile.ZipFile(spoof_whl, "w") as zf:
            zf.writestr(
                "unpackr-1.8.0.dist-info/METADATA",
                "Metadata-Version: 2.1\nName: unpackr\nVersion: 1.8.0\n\nVersion: 1.9.0\n",
            )
        with pytest.raises(UpdateError, match="version mismatch"):
            verify_wheel_archive(spoof_whl, "1.9.0")

        # _TrustedRedirectHandler rejects redirects off trusted hosts
        handler = _TrustedRedirectHandler()
        import urllib.request

        req = urllib.request.Request(LATEST_RELEASE_URL)
        with pytest.raises(UpdateError):
            handler.redirect_request(req, None, 302, "Found", {}, "https://evil.example.com/a.whl")

        # _https_get_bytes maps 403/404 and size ceiling
        class _FakeResp:
            def __init__(self, payload: bytes):
                self._buf = io.BytesIO(payload)

            def geturl(self):
                return LATEST_RELEASE_URL

            def read(self, n):
                return self._buf.read(n)

            def __enter__(self):
                return self

            def __exit__(self, *_a):
                return False

        monkeypatch.setattr("urllib.request.OpenerDirector.open", lambda *_a, **_k: _FakeResp(b"ok"))
        assert _https_get_bytes(LATEST_RELEASE_URL) == b"ok"
        monkeypatch.setattr("urllib.request.OpenerDirector.open", lambda *_a, **_k: _FakeResp(b"0123456789"))
        with pytest.raises(UpdateError, match="safety limit"):
            _https_get_bytes(LATEST_RELEASE_URL, max_bytes=4)
        monkeypatch.setattr(
            "urllib.request.OpenerDirector.open",
            lambda *_a, **_k: (_ for _ in ()).throw(
                urllib.error.HTTPError(LATEST_RELEASE_URL, 403, "rate limit", {}, None)
            ),
        )
        with pytest.raises(UpdateError, match="403"):
            _https_get_bytes(LATEST_RELEASE_URL)
