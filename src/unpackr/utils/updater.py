"""On-demand release check and verified update for Unpackr.

Runs ONLY when the user invokes ``unpackr update`` or ``unpackr update --check``.
Never checks automatically, never sends telemetry, and never writes a log file.
"""

from __future__ import annotations

import email.parser
import hashlib
import hmac
import importlib.metadata
import json
import platform
import re
import shutil
import ssl
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

from unpackr.utils.filesystem_policy import has_parent_traversal, is_absolute_member_path
from unpackr.utils.platform_support import safe_which
from unpackr.version import __version__

_REAL_SHUTIL_WHICH = shutil.which

REPO = "blisspixel/unpackr"
LATEST_RELEASE_URL = f"https://api.github.com/repos/{REPO}/releases/latest"
_TRUSTED_HOSTS = frozenset(
    {
        "api.github.com",
        "github.com",
        "objects.githubusercontent.com",
        "release-assets.githubusercontent.com",
    }
)
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
_SEMVER_RE = re.compile(r"^v?(\d+)\.(\d+)\.(\d+)$")
_HTTP_TIMEOUT_SECONDS = 20
_MAX_DOWNLOAD_BYTES = 50 * 1024 * 1024  # 50 MiB hard ceiling for wheel download
_MAX_WHEEL_UNCOMPRESSED_BYTES = 100 * 1024 * 1024  # 100 MiB ceiling against wheel ZIP bombs
_MAX_METADATA_BYTES = 2 * 1024 * 1024  # 2 MiB ceiling for METADATA member read
_MAX_CHECKSUM_BYTES = 1024 * 1024  # 1 MiB ceiling for checksum files
_INSTALLER_TIMEOUT_SECONDS = 300


class UpdateError(RuntimeError):
    """Raised when checking, downloading, verifying, or installing an update fails."""


@dataclass(frozen=True)
class TlsCapabilityReport:
    """Honest runtime TLS capability probe without claiming negotiated PQ transport."""

    python_version: str
    openssl_version: str
    tls_v1_3_supported: bool
    minimum_version_enforced: str | None
    pq_kex_negotiated: str | None = None
    pq_transport_claimed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "python_version": self.python_version,
            "openssl_version": self.openssl_version,
            "tls_v1_3_supported": self.tls_v1_3_supported,
            "minimum_version_enforced": self.minimum_version_enforced,
            "pq_kex_negotiated": self.pq_kex_negotiated,
            "pq_transport_claimed": self.pq_transport_claimed,
        }


def inspect_tls_capabilities() -> TlsCapabilityReport:
    """Inspect local Python/OpenSSL TLS 1.3 support without making live network calls.

    Reports local runtime capability only. Negotiated post-quantum key exchange cannot
    be inferred from local capability or HTTPS alone and is always reported as None/False.
    """
    tls13_supported = bool(getattr(ssl, "HAS_TLSv1_3", False))
    return TlsCapabilityReport(
        python_version=platform.python_version(),
        openssl_version=ssl.OPENSSL_VERSION,
        tls_v1_3_supported=tls13_supported,
        minimum_version_enforced="TLSv1.3" if tls13_supported else None,
        pq_kex_negotiated=None,
        pq_transport_claimed=False,
    )


def _build_tls13_ssl_context() -> ssl.SSLContext:
    """Build a fail-closed SSLContext enforcing TLS 1.3 minimum protocol version."""
    if not getattr(ssl, "HAS_TLSv1_3", False):
        raise UpdateError(
            "Local Python SSL runtime does not support TLS 1.3; refusing to fetch updates over older TLS versions"
        )
    ctx = ssl.create_default_context()
    ctx.minimum_version = ssl.TLSVersion.TLSv1_3
    return ctx


@dataclass(frozen=True)
class ReleaseAsset:
    name: str
    download_url: str
    digest: str | None = None  # Optional GitHub API "sha256:<hex>" digest


@dataclass(frozen=True)
class ReleaseInfo:
    tag: str
    version: str
    html_url: str
    assets: tuple[ReleaseAsset, ...]

    def find_wheel(self) -> ReleaseAsset | None:
        wheel_re = re.compile(
            rf"^unpackr-{re.escape(self.version)}-[A-Za-z0-9._-]+-[A-Za-z0-9._-]+-[A-Za-z0-9._-]+\.whl$"
        )
        for asset in self.assets:
            if wheel_re.match(asset.name):
                return asset
        return None

    def find_checksum_asset(self, wheel_name: str) -> ReleaseAsset | None:
        exact_sidecar = f"{wheel_name}.sha256"
        for asset in self.assets:
            if asset.name == exact_sidecar:
                return asset
        for asset in self.assets:
            if asset.name in ("SHA256SUMS.txt", "SHA256SUMS", "checksums.txt"):
                return asset
        return None


def parse_version(text: str) -> tuple[int, int, int] | None:
    """Parse ``1.8.0`` or ``v1.8.0`` into a comparable 3-tuple."""
    match = _SEMVER_RE.match(text.strip())
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def is_newer_version(latest: str, current: str = __version__) -> bool:
    """Return True when ``latest`` is strictly newer than ``current``."""
    latest_v = parse_version(latest)
    current_v = parse_version(current)
    if latest_v is None or current_v is None:
        return False
    return latest_v > current_v


def _validate_https_url(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.scheme != "https":
        raise UpdateError(f"Refusing non-HTTPS URL: {url}")
    if parsed.username or parsed.password:
        raise UpdateError(f"Refusing URL with embedded credentials: {url}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise UpdateError(f"Refusing malformed URL port: {url}") from exc
    if port not in (None, 443):
        raise UpdateError(f"Refusing non-standard HTTPS port {port}: {url}")
    host = (parsed.hostname or "").lower()
    if host not in _TRUSTED_HOSTS:
        raise UpdateError(f"Refusing untrusted host: {host or url}")
    decoded_path = urllib.parse.unquote(parsed.path)
    if "\\" in decoded_path or any(seg == ".." for seg in decoded_path.split("/")):
        raise UpdateError(f"Refusing URL with path traversal: {url}")
    if host == "github.com" and not parsed.path.startswith(f"/{REPO}/"):
        raise UpdateError(f"Refusing github.com URL outside {REPO}: {url}")
    if host == "api.github.com" and not parsed.path.startswith(f"/repos/{REPO}/"):
        raise UpdateError(f"Refusing api.github.com URL outside {REPO}: {url}")
    return url


class _TrustedRedirectHandler(urllib.request.HTTPRedirectHandler):
    """Allow HTTP redirects only to trusted HTTPS GitHub hosts."""

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: Any,
        code: int,
        msg: str,
        headers: Any,
        newurl: str,
    ) -> urllib.request.Request | None:
        _validate_https_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _https_get_bytes(
    url: str, *, accept: str = "application/octet-stream", max_bytes: int = _MAX_DOWNLOAD_BYTES
) -> bytes:
    """Fetch bytes over HTTPS from a trusted GitHub host (no file://, http://, or ftp:// handlers)."""
    _validate_https_url(url)
    tls_context = _build_tls13_ssl_context()
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.HTTPSHandler(context=tls_context))
    opener.add_handler(_TrustedRedirectHandler())
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    request = urllib.request.Request(
        url,
        headers={
            "Accept": accept,
            "User-Agent": f"unpackr/{__version__}",
        },
    )
    try:
        with opener.open(request, timeout=_HTTP_TIMEOUT_SECONDS) as response:
            final_url = response.geturl()
            if isinstance(final_url, str):
                _validate_https_url(final_url)
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = response.read(64 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > max_bytes:
                    raise UpdateError(f"Download exceeded {max_bytes} byte safety limit")
                chunks.append(chunk)
            return b"".join(chunks)
    except urllib.error.HTTPError as exc:
        if exc.code == 403:
            raise UpdateError("GitHub rate limit reached (HTTP 403); retry later") from exc
        if exc.code == 404:
            raise UpdateError("No published GitHub release found yet (HTTP 404)") from exc
        raise UpdateError(f"GitHub request failed (HTTP {exc.code})") from exc
    except urllib.error.URLError as exc:
        raise UpdateError(f"Could not reach GitHub: {exc.reason}") from exc
    except OSError as exc:
        raise UpdateError(f"Network error while contacting GitHub: {exc}") from exc


def fetch_latest_release(
    *,
    fetcher: Callable[[str, str], bytes] | None = None,
) -> ReleaseInfo:
    """Query the GitHub Releases API once for the latest published Unpackr release."""
    if fetcher is None:
        raw = _https_get_bytes(LATEST_RELEASE_URL, accept="application/vnd.github+json", max_bytes=2 * 1024 * 1024)
    else:
        raw = fetcher(LATEST_RELEASE_URL, "application/vnd.github+json")
    try:
        payload = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise UpdateError(f"Invalid release metadata from GitHub: {exc}") from exc
    if not isinstance(payload, dict):
        raise UpdateError("Unexpected release metadata format from GitHub")
    data = cast("dict[str, Any]", payload)

    tag = str(data.get("tag_name") or "").strip()
    default_html = f"https://github.com/{REPO}/releases"
    raw_html = str(data.get("html_url") or default_html).strip()
    try:
        html_url = _validate_https_url(raw_html)
    except UpdateError:
        html_url = default_html
    if not tag:
        raise UpdateError("GitHub latest release response did not include a tag_name")

    raw_assets: object = data.get("assets")
    assets: list[ReleaseAsset] = []
    if isinstance(raw_assets, list):
        for item in cast("list[object]", raw_assets):
            if not isinstance(item, dict):
                continue
            entry = cast("dict[str, object]", item)
            name = str(entry.get("name") or "").strip()
            dl_url = str(entry.get("browser_download_url") or "").strip()
            digest_val = entry.get("digest")
            digest = str(digest_val).strip() if isinstance(digest_val, str) and digest_val.strip() else None
            if name and dl_url:
                assets.append(ReleaseAsset(name=name, download_url=dl_url, digest=digest))

    return ReleaseInfo(
        tag=tag,
        version=tag.lstrip("v"),
        html_url=html_url,
        assets=tuple(assets),
    )


def parse_sha256_for_file(checksum_text: str, filename: str, *, allow_bare: bool = True) -> str | None:
    """Extract the expected lowercase 64-hex SHA-256 digest for ``filename``.

    Returns None when no matching digest exists or when conflicting digests are listed.
    """
    target = Path(filename).name
    matched: set[str] = set()
    for raw_line in checksum_text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split()
        if not parts:
            continue
        digest = parts[0].lower()
        if not _SHA256_RE.match(digest):
            continue
        if len(parts) == 1:
            if allow_bare:
                # Bare single-digest sidecar (<file>.sha256)
                matched.add(digest)
            continue
        listed_name = Path(parts[-1].lstrip("*")).name
        if listed_name == target:
            matched.add(digest)
    return next(iter(matched)) if len(matched) == 1 else None


def verify_wheel_archive(wheel_path: Path, expected_version: str) -> None:
    """Inspect a downloaded wheel for ZIP-bomb bounds, safe member paths, and package METADATA."""
    try:
        with zipfile.ZipFile(wheel_path) as zf:
            total_uncompressed = 0
            metadata_text: str | None = None
            for info in zf.infolist():
                if stat.S_ISLNK((info.external_attr >> 16) & 0o170000):
                    raise UpdateError(f"Wheel contains symlink member: {info.filename!r}")
                if is_absolute_member_path(info.filename) or has_parent_traversal(info.filename):
                    raise UpdateError(f"Wheel contains unsafe member path: {info.filename!r}")
                total_uncompressed += max(0, info.file_size)
                if total_uncompressed > _MAX_WHEEL_UNCOMPRESSED_BYTES:
                    raise UpdateError(f"Wheel exceeds {_MAX_WHEEL_UNCOMPRESSED_BYTES} byte uncompressed safety limit")
                if info.filename.endswith(".dist-info/METADATA"):
                    if metadata_text is not None:
                        raise UpdateError("Wheel contains multiple package METADATA entries")
                    if info.file_size > _MAX_METADATA_BYTES:
                        raise UpdateError(f"Wheel METADATA exceeds {_MAX_METADATA_BYTES} byte limit")
                    with zf.open(info) as member_fh:
                        raw_meta = member_fh.read(_MAX_METADATA_BYTES + 1)
                    if len(raw_meta) > _MAX_METADATA_BYTES:
                        raise UpdateError(f"Wheel METADATA exceeds {_MAX_METADATA_BYTES} byte limit")
                    metadata_text = raw_meta.decode("utf-8", errors="replace")
    except zipfile.BadZipFile as exc:
        raise UpdateError(f"Downloaded wheel {wheel_path.name} is not a valid wheel archive") from exc
    if not metadata_text:
        raise UpdateError(f"Downloaded wheel {wheel_path.name} is missing .dist-info/METADATA")
    msg = email.parser.Parser().parsestr(metadata_text, headersonly=True)
    if len(msg.get_all("Name", [])) != 1 or len(msg.get_all("Version", [])) != 1:
        raise UpdateError("Wheel METADATA must contain exactly one Name and one Version")
    pkg_name = str(msg.get("Name") or "").strip()
    pkg_version = str(msg.get("Version") or "").strip()
    if pkg_name.lower() != "unpackr":
        raise UpdateError(f"Wheel package name mismatch: expected 'unpackr', got {pkg_name!r}")
    if pkg_version != expected_version:
        raise UpdateError(f"Wheel version mismatch: expected {expected_version!r}, got {pkg_version!r}")


def verify_sha256(file_path: Path, expected_hex: str) -> bool:
    """Verify ``file_path`` against a 64-character lowercase SHA-256 hex digest."""
    normalized = expected_hex.strip().lower()
    if normalized.startswith("sha256:"):
        normalized = normalized[7:]
    if not _SHA256_RE.match(normalized):
        return False
    with file_path.open("rb") as fh:
        actual = hashlib.file_digest(fh, "sha256").hexdigest().lower()
    return hmac.compare_digest(actual, normalized)


def detect_install_method(
    *,
    prefix: Path | None = None,
    module_file: Path | None = None,
) -> str:
    """Detect how Unpackr is installed: ``source``, ``uv``, ``pipx``, or ``pip``."""
    # 1. Check PEP 610 direct_url.json for editable installs.
    try:
        dist = importlib.metadata.distribution("unpackr")
        direct_raw = dist.read_text("direct_url.json")
        if direct_raw:
            direct = json.loads(direct_raw)
            if isinstance(direct, dict):
                dir_info = cast("dict[str, Any]", direct).get("dir_info")
                if isinstance(dir_info, dict) and cast("dict[str, Any]", dir_info).get("editable") is True:
                    return "source"
    except importlib.metadata.PackageNotFoundError, json.JSONDecodeError, OSError:
        pass

    # 2. Check whether running directly from a git source checkout.
    src_path = (module_file or Path(__file__)).resolve()
    for parent in src_path.parents:
        if (parent / ".git").exists() and (parent / "pyproject.toml").is_file():
            return "source"

    # 3. Check isolated tool environments (uv tool / pipx).
    env_prefix = (prefix or Path(sys.prefix)).resolve()
    parts_lower = [p.lower() for p in env_prefix.parts]
    for idx, part in enumerate(parts_lower):
        if part == "uv" and idx + 1 < len(parts_lower) and parts_lower[idx + 1] == "tools":
            return "uv"
        if part == "pipx" and idx + 1 < len(parts_lower) and parts_lower[idx + 1] == "venvs":
            return "pipx"

    return "pip"


def install_command_for(method: str, wheel_path: Path) -> list[str]:
    """Return the package-manager command to install a verified local wheel."""
    which_fn = shutil.which if shutil.which is not _REAL_SHUTIL_WHICH else safe_which
    if method == "uv":
        uv_bin = which_fn("uv")
        if not uv_bin:
            raise UpdateError("uv was not found on PATH; reinstall manually with uv tool install")
        return [uv_bin, "tool", "install", "--force", str(wheel_path)]
    if method == "pipx":
        pipx_bin = which_fn("pipx")
        if not pipx_bin:
            raise UpdateError("pipx was not found on PATH; reinstall manually with pipx install --force")
        return [pipx_bin, "install", "--force", str(wheel_path)]
    return [sys.executable, "-m", "pip", "install", "--upgrade", str(wheel_path)]


def _prompt_confirm(question: str, *, assume_yes: bool) -> bool:
    if assume_yes:
        return True
    try:
        is_tty = sys.stdin.isatty()
    except AttributeError, ValueError:
        is_tty = False
    if not is_tty:
        return False
    try:
        answer = input(f"{question} [y/N]: ").strip().lower()
    except EOFError:
        return False
    return answer in ("y", "yes")


def run_update(
    *,
    check_only: bool = False,
    assume_yes: bool = False,
    json_output: bool = False,
    current_version: str = __version__,
    fetcher: Callable[[str, str], bytes] | None = None,
    confirm: Callable[[str], bool] | None = None,
    install_method: str | None = None,
    installer: Callable[[list[str]], int] | None = None,
    write: Callable[[str], None] = print,
) -> int:
    """Execute ``unpackr update [--check] [--yes] [--json]``."""
    try:
        release = fetch_latest_release(fetcher=fetcher)
    except UpdateError as exc:
        if json_output:
            write(json.dumps({"current_version": current_version, "status": "error", "error": str(exc)}, indent=2))
        else:
            write(f"Update check failed: {exc}")
        return 1

    update_available = is_newer_version(release.version, current_version)
    method = install_method or detect_install_method()

    payload: dict[str, Any] = {
        "current_version": current_version,
        "latest_version": release.version,
        "latest_tag": release.tag,
        "release_notes_url": release.html_url,
        "update_available": update_available,
        "install_method": method,
        "status": "update_available" if update_available else "up_to_date",
    }

    if not update_available:
        if json_output:
            write(json.dumps(payload, indent=2))
        else:
            write(f"Unpackr {current_version} is already up to date (latest: {release.tag}).")
            write(f"Release notes: {release.html_url}")
        return 0

    if check_only:
        if json_output:
            write(json.dumps(payload, indent=2))
        else:
            write(f"Update available: {current_version} -> {release.tag}")
            write(f"Release notes: {release.html_url}")
            if method == "source":
                write(
                    "Source checkout detected. Update with: git pull (then reinstall in your virtualenv or with uv tool install --reinstall .)"
                )
            else:
                write("Run `unpackr update` to download, verify, and install it.")
        return 0

    if method == "source":
        payload["status"] = "source_checkout"
        if json_output:
            write(json.dumps(payload, indent=2))
        else:
            write(f"Update available: {current_version} -> {release.tag}")
            write(f"Release notes: {release.html_url}")
            write(
                "Unpackr is running from a source checkout, so `unpackr update` will not overwrite another environment."
            )
            write(
                "Update your checkout instead: git pull (then reinstall in your virtualenv or with uv tool install --reinstall .)"
            )
        return 0

    wheel = release.find_wheel()
    if wheel is None:
        msg = f"Release {release.tag} does not publish an installable wheel asset."
        if json_output:
            payload["status"] = "error"
            payload["error"] = msg
            write(json.dumps(payload, indent=2))
        else:
            write(f"Update available: {current_version} -> {release.tag}")
            write(f"Release notes: {release.html_url}")
            write(f"Cannot install automatically: {msg}")
        return 1

    checksum_asset = release.find_checksum_asset(wheel.name)
    if checksum_asset is None and not wheel.digest:
        msg = f"Release {release.tag} has no SHA-256 checksum asset or digest for {wheel.name}; refusing unverified install."
        if json_output:
            payload["status"] = "verification_failed"
            payload["error"] = msg
            write(json.dumps(payload, indent=2))
        else:
            write(f"Update aborted: {msg}")
        return 1

    if not json_output:
        write(f"Update available: {current_version} -> {release.tag}")
        write(f"Release notes: {release.html_url}")

    if confirm is not None:
        confirmed = confirm(f"Download, verify, and install {wheel.name} via {method}?")
    elif json_output and not assume_yes:
        confirmed = False
    else:
        confirmed = _prompt_confirm(f"Download, verify, and install {wheel.name} via {method}?", assume_yes=assume_yes)
    if not confirmed:
        payload["status"] = "cancelled"
        if json_output:
            if confirm is None and not assume_yes:
                payload["hint"] = "pass --yes to install without prompting"
            write(json.dumps(payload, indent=2))
        else:
            try:
                non_tty = not sys.stdin.isatty()
            except AttributeError, ValueError:
                non_tty = True
            if confirm is None and not assume_yes and non_tty:
                write("Update cancelled (no interactive terminal; pass --yes to install without prompting).")
            else:
                write("Update cancelled; current installation unchanged.")
        return 0

    def _download(url: str, *, max_bytes: int = _MAX_DOWNLOAD_BYTES) -> bytes:
        if fetcher is not None:
            return fetcher(url, "application/octet-stream")
        return _https_get_bytes(url, accept="application/octet-stream", max_bytes=max_bytes)

    try:
        with tempfile.TemporaryDirectory(prefix="unpackr-update-") as tmp:
            tmp_dir = Path(tmp)
            wheel_path = tmp_dir / Path(wheel.name).name
            if not json_output:
                write(f"Downloading {wheel.name}...")
            wheel_path.write_bytes(_download(wheel.download_url))

            verified_sources = 0
            if checksum_asset is not None:
                if not json_output:
                    write(f"Verifying SHA-256 against {checksum_asset.name}...")
                checksum_text = _download(checksum_asset.download_url, max_bytes=_MAX_CHECKSUM_BYTES).decode(
                    "utf-8", errors="replace"
                )
                expected_hex = parse_sha256_for_file(
                    checksum_text, wheel.name, allow_bare=checksum_asset.name.endswith(".sha256")
                )
                if not expected_hex:
                    raise UpdateError(
                        f"Checksum file {checksum_asset.name} has no valid SHA-256 entry for {wheel.name}"
                    )
                if not verify_sha256(wheel_path, expected_hex):
                    raise UpdateError(f"SHA-256 verification failed for {wheel.name} against {checksum_asset.name}")
                verified_sources += 1

            if wheel.digest:
                if not verify_sha256(wheel_path, wheel.digest):
                    raise UpdateError(f"GitHub release digest verification failed for {wheel.name}")
                verified_sources += 1

            if verified_sources == 0:
                raise UpdateError(f"No checksum available to verify {wheel.name}")

            verify_wheel_archive(wheel_path, release.version)

            cmd = install_command_for(method, wheel_path)
            if not json_output:
                write(f"Installing via {method}...")
            if installer is not None:
                rc = installer(cmd)
                installer_detail = ""
            else:
                try:
                    proc = subprocess.run(
                        cmd,
                        check=False,
                        timeout=_INSTALLER_TIMEOUT_SECONDS,
                        capture_output=json_output,
                        text=json_output,
                    )
                    rc = proc.returncode
                    raw_err = (proc.stderr or proc.stdout or "").strip() if json_output else ""
                    installer_detail = f" ({raw_err[-240:]})" if raw_err else ""
                except subprocess.TimeoutExpired as exc:
                    raise UpdateError(
                        f"Installer timed out after {_INSTALLER_TIMEOUT_SECONDS}s; current installation may need re-check."
                    ) from exc
                except OSError as exc:
                    raise UpdateError(f"Could not launch installer: {exc}") from exc
            if rc != 0:
                raise UpdateError(f"Installer exited with code {rc}{installer_detail}; current installation unchanged.")
    except UpdateError as exc:
        if json_output:
            payload["status"] = "error"
            payload["error"] = str(exc)
            write(json.dumps(payload, indent=2))
        else:
            write(f"Update failed: {exc}")
        return 1

    payload["status"] = "updated"
    payload["artifact"] = wheel.name
    if json_output:
        write(json.dumps(payload, indent=2))
    else:
        write(f"Verified and installed Unpackr {release.tag} ({wheel.name}) via {method}.")
    return 0
