# Platform Support

Unpackr targets **Windows, Linux, and macOS** with the same safety contract.

Cross-platform policy helpers:

- `src/unpackr/utils/platform_support.py` — tools, processes, force-delete
- `src/unpackr/utils/filesystem_policy.py` — path containment, case collisions, symlink farms, Unicode

## Install External Tools

Minimum supported versions:

- `7z` / `7zz`: `25.01+` (required; resolves CVE-2025-55188 and CVE-2025-11001/11002 symlink handling bugs. Legacy `p7zip` 16.02 is unsupported; builds `22.0`–`25.00` require `"allow_legacy_7z": true` in config)
- `par2`: `0.8.1+` (recommended)
- `ffmpeg`: `4.4+` (recommended)

Supported archive formats: RAR (single, `.partNN.rar`, `.rar` + `.rNN`), 7z (single and `.7z.NNN`), and ZIP (single and spanned `.zNN` + `.zip`).

### Windows

- Required: [7-Zip](https://www.7-zip.org/) (`7z` on `PATH` or absolute path in config `tool_paths`)
- Recommended: [par2cmdline](https://github.com/Parchive/par2cmdline), [ffmpeg](https://ffmpeg.org/)

### Debian / Ubuntu

```bash
sudo apt update
sudo apt install 7zip par2 ffmpeg   # Debian 12+ (rebased 26.x) / Ubuntu 26.04+; on Ubuntu 24.04 apt ships 23.01, so install static 7zz 25.01+ from 7-zip.org
```

### Fedora / RHEL

```bash
sudo dnf install 7zip par2cmdline ffmpeg
```

### Arch / Manjaro / Omarchy

```bash
sudo pacman -S 7zip par2cmdline ffmpeg
```

### macOS (Homebrew)

```bash
brew install sevenzip par2 ffmpeg   # provides 7zz; Homebrew's p7zip (16.02) is below the 22.0 minimum
```

### Without Root Access

The official static `7zz` binary from [7-zip.org](https://www.7-zip.org/download.html) runs from any directory. Point your config at it:

```json
"tool_paths": {"7z": ["/path/to/7zz"]}
```

### Default Log And Destination Paths

Logs are written to a per-user directory unless `log_folder` in config is an absolute path:

- Linux: `~/.local/state/unpackr/logs`
- macOS: `~/Library/Logs/unpackr/logs`
- Windows: `%LOCALAPPDATA%\unpackr\logs`

A missing destination folder is created automatically on a live run when its parent directory exists.

Then install Unpackr:

```bash
uv tool install git+https://github.com/blisspixel/unpackr@v1.11.1
# pipx install git+https://github.com/blisspixel/unpackr@v1.11.1
unpackr-doctor
```

## Launchers

After `uv tool install .` (or `pipx install .`), console scripts are available on every OS:

- `unpackr`
- `unpackr-doctor`
- `vhealth` — same multi-OS support as unpackr (pathlib scanning, symlink refusal, ffmpeg via PATH)

### vhealth notes

```bash
vhealth --version
vhealth ~/Videos                 # Linux / macOS
vhealth "G:\Videos"              # Windows
vhealth ~/Videos --min-resolution 720p
vhealth ~/Videos --incremental   # reuse verified ledger for unchanged files
vhealth ~/Videos --recheck       # force fresh check of every file
vhealth ~/Videos --delete-bad    # destructive; countdown applies
```

- Works on Windows, Linux, and macOS.
- **ffmpeg** is recommended for corruption/resolution checks; sample-size and exact-duplicate hashing still run without it.
- Runs health validation before byte-exact SHA-256 duplicate matching, ignores same-inode hard links `(st_dev, st_ino)` during duplicate detection, removes flagged files through Unpackr's `delete_mode` (quarantine by default), and reports similar/copy-named files without deleting them.
- Opt-in `--incremental` mode reuses Unpackr/vhealth SQLite verification ledger records (`size`, `mtime_ns`, POSIX `ctime_ns`, `dev`/`ino`, `rules_version`) while rolling through the oldest `vhealth_reverify_percent` (default `5%`) entries; `--delete-bad` never acts on cached ledger entries without fresh verification.
- Without an interactive terminal, delete prompts default to `No`; pass `--yes` or `--no` to decide up front, `--json` for a machine summary, or `--no-color` for plain output.
- Symlinks/junctions are skipped during scans (fail closed).
- `~/...` home expansion is supported on all platforms.

From a source checkout:

| OS | Launchers |
|----|-----------|
| Windows | `unpackr.bat`, `unpackr-doctor.bat`, `vhealth.bat` |
| Linux / macOS | `./unpackr.sh`, `./unpackr-doctor.sh`, `./vhealth.sh` |

```bash
chmod +x unpackr.sh unpackr-doctor.sh vhealth.sh
```

## Filesystem Quirk Matrix

| Quirk | Policy | Notes |
|-------|--------|-------|
| Case-insensitive volume (NTFS default, many SMB shares, APFS default) | Warn via doctor probe; preserve exact names; log collisions when names differ only by case | Linux ext4 is usually case-sensitive and will keep both `A.mkv` and `a.mkv` |
| Case-sensitive volume (typical Linux, APFS case-sensitive) | Exact-name operations; still sanitize Windows-hostile characters for portability | Prefer unique basenames if files may later land on Windows/NAS |
| Symlink / junction / reparse point | **Fail closed** on destructive cleanup and force-delete | Never follow linklike trees when deleting |
| Symlink farm inside a folder | Tree treated as unsafe for force-delete | Protects against delete-outside-root accidents |
| Non-ASCII names (Unicode, CJK, Cyrillic) | Supported for discovery; sanitization transliterates for portable outputs | macOS often stores NFD; Linux often NFC — NFC normalization is used in policy helpers |
| Control characters / null bytes in paths | Rejected | Config `log_folder` and archive members included |
| Absolute / `..` / drive-letter archive members | Rejected before extract | Windows-style `\` members are normalized on POSIX too |
| Long paths | Filenames sanitized with length headroom | Prefer short destination roots on Windows |
| Network mounts (SMB/NFS) | Supported with reduced performance and stricter permission surprises | Run `--dry-run` first; avoid deleting across mount points via symlinks |
| Bind mounts / ZFS datasets | Treated as ordinary paths unless linklike | Confirm free space on the actual dataset |

`unpackr-doctor` now prints a filesystem probe (`case_sensitive`, `symlinks`, `non_ascii`) for the working directory.

## Multi-User NAS And Permissions

Recommended layout:

```text
/data/incoming   # source downloads (group-writable)
/data/library    # destination library (group-writable)
/var/log/unpackr # optional logs when log_folder is absolute
```

Guidance:

1. Run Unpackr as a dedicated service account with rights only to source + destination + log folder.
2. Prefer group-writable directories (`2775` on POSIX with setgid bit) so multiple operators share outputs without world-writable trees.
3. Do not run as root unless required by mount policy; root can bypass permission failures that mask misconfiguration.
4. On Windows shares, grant Modify on the share and NTFS ACLs for the service account only.
5. Keep source and destination on the same volume when possible so moves stay atomic; cross-volume moves fall back to copy+delete.
6. If antivirus or indexer locks files, allowlist the service account and destination path rather than weakening safety retries.

## SELinux / AppArmor Notes

These only apply when confinement frameworks are enforcing.

### SELinux (RHEL/Fedora/CentOS)

Symptoms:

- `Permission denied` despite correct DAC permissions
- Doctor write probe fails under a service unit but succeeds interactively

Checks:

```bash
getenforce
ls -Z /data/incoming /data/library
ausearch -m avc -ts recent | tail
```

Remediation patterns:

- Label content directories appropriately for the service domain, or run the unit in an unconfined domain only if policy owners accept the risk.
- Prefer proper `semanage fcontext` + `restorecon` over broad `chmod 777`.
- Capture AVCs before requesting a local policy module; do not disable SELinux for production media hosts.

### AppArmor (Ubuntu/Debian)

Symptoms:

- Denied open/create under `/data/...` for a confined profile
- Subprocess helper (`7z`, `ffmpeg`) blocked from reading source archives

Checks:

```bash
sudo aa-status
sudo journalctl -k | grep -i apparmor | tail
```

Remediation patterns:

- Extend the profile to allow read on source, write on destination, execute for `7z`/`par2`/`ffmpeg`.
- Prefer profile updates over putting the binary in complain mode permanently.

## Performance Evidence

Before any concurrency or throughput change, capture a micro-benchmark report:

```bash
python scripts/benchmark_harness.py -o benchmarks/baseline-$(python -c "import platform;print(platform.system().lower())").json
```

The report includes hardware profile, filesystem probe, sequential/random read rates, and CPU score. Attach before/after JSON in PRs that claim performance gains.

See [BENCHMARKS.md](BENCHMARKS.md).

## CI Expectations

- Windows: full regression suite + coverage gate, plus a required real-tool job (`7zip`/`par2`/`ffmpeg`). A skip because one of those tools is missing fails the job.
- Linux: full regression suite + coverage gate on 3.14 + real-tool checks (`7zip`/`par2`/`ffmpeg`)
- macOS: expanded platform/safety/doctor/archive suite + optional real-tool checks
