License: Apache 2.0 + Commons Clause (see [`LICENSE`](LICENSE))

Personal/research/sharing use free.

Commercial/enterprise products require separate license from Nick Seal.

# Unpackr

**Version 1.8.0** · December 2026

Unpackr turns a messy downloads folder (Usenet, torrents, whatever landed there) into a clean one. It repairs and unpacks archives, checks every video, moves the good ones to your library, keeps the music, photos and documents it finds, and **deletes everything else**. Deleting the junk is the point. It runs on **Windows, Linux, and macOS**.

Point it at a downloads folder, not at folders you curate by hand, and run it yourself when you are ready to clean. Marker files (`.part`, `.!qB`), archives that cannot be unpacked, and damaged videos are junk. A video still being written under its final name is kept (`video_still_writing`) until a later run. Unpackr is meant to be run by hand, not on a schedule.

![Unpackr live dashboard mock](docs/assets/unpackr-dashboard.png)

*Example dashboard mid-run: progress, stats, current folder action, and status line. Paths and counts are illustrative.*

## What It Does

- **Keeps** videos that play (moved to the destination, renamed sensibly), music, photo and document collections, anything it does not recognise, and a final-name video that is still being written.
- **Repairs and unpacks** RAR, 7z and zip sets, using PAR2 to fix damaged or obfuscated (renamed) volumes.
- **Deletes** samples, previews, trailers, damaged or truncated videos, unfinished download markers such as `.part` and `.!qB`, archive volumes after a clean extraction, `.par2`/`.nfo`/`.sfv` and tracker spam, bait executables, and the folders left empty.
- **Undo is one command away**: removals go to a quarantine folder for 14 days by default (`unpackr restore latest --source "~/Downloads"`). Use `--dry-run` to see the plan first.

## Requirements

- **OS:** Windows, Linux, or macOS
- Python `3.11+` (tested on `3.11` through `3.15`)
- Required: [7-Zip](https://www.7-zip.org/) 22.0+ (`7zz` or `7z` on PATH; the old `p7zip` 16.02 is too old)
- Recommended: [par2cmdline](https://github.com/Parchive/par2cmdline), [ffmpeg](https://ffmpeg.org/)

Minimum supported versions:
- `7z` / `7zz`: `22.0+` (required)
- `par2`: `0.8.1+` (recommended)
- `ffmpeg`: `4.4+` (recommended)

Package-manager examples:

```bash
# Debian / Ubuntu
sudo apt install 7zip par2 ffmpeg   # Debian 12+, Ubuntu 24.04+

# Fedora
sudo dnf install 7zip par2cmdline ffmpeg

# Arch / Manjaro / Omarchy
sudo pacman -S 7zip par2cmdline ffmpeg

# macOS (Homebrew)
brew install sevenzip par2 ffmpeg   # provides 7zz
```

Windows: install [7-Zip](https://www.7-zip.org/), then put `par2` and `ffmpeg` on `PATH` (or set absolute paths in config `tool_paths`).

No root access: the official static `7zz` from [7-zip.org](https://www.7-zip.org/download.html) runs from any folder; set `"tool_paths": {"7z": ["/path/to/7zz"]}` in your config.

Archives: RAR (single, `.partNN.rar`, `.rar` + `.rNN`), 7z (single and `.7z.NNN`) and ZIP (single and spanned `.zNN` + `.zip`) are extracted.

Logs go to a per-user folder (`~/.local/state/unpackr/logs` on Linux, `~/Library/Logs/unpackr/logs` on macOS, `%LOCALAPPDATA%\unpackr\logs` on Windows) unless `log_folder` is an absolute path. A missing destination folder is created on a live run when its parent exists.

## Install

Arch, Debian, Ubuntu, and other systems mark Python as externally managed (PEP 668), so install Unpackr into its own environment:

```bash
# Install a pinned release tag (or download a verified wheel from GitHub Releases)
uv tool install git+https://github.com/blisspixel/unpackr@v1.8.0
# or, from a checkout: uv tool install .
# pipx install git+https://github.com/blisspixel/unpackr@v1.8.0
unpackr --help
unpackr-doctor
unpackr update --check   # on-demand check against GitHub Releases (no automatic phone-home)
```

Run `unpackr-doctor` before live processing and resolve blocking issues first.

From a virtualenv, `python -m pip install .` still installs the same console scripts. Contributor tooling belongs in a virtualenv too:

```bash
python -m venv .venv
. .venv/bin/activate
python -m pip install -e ".[dev]"
pre-commit install
pre-commit run --all-files
```

Current engineering baseline:
- full regression suite required to pass
- `80%` minimum coverage enforced in CI
- strict type checking (`mypy --strict` and Pyright strict) on `src/unpackr`
- enforced local + CI gate via `ruff`, `mypy`, `pyright`, `bandit`, `pytest`, coverage, and `pre-commit`

## Quick Start

```bash
# Preview only (no file changes)
unpackr --source "~/Downloads" --destination "~/Videos" --dry-run

# Show plan and exit
unpackr --source "~/Downloads" --destination "~/Videos" --show-plan

# Live run
unpackr --source "~/Downloads" --destination "~/Videos"

# Resume after an interrupted live run
unpackr --source "~/Downloads" --destination "~/Videos" --resume
```

On Windows, drive-letter paths work the same way:

```powershell
unpackr --source "G:\Downloads" --destination "G:\Videos" --dry-run
```

The option is spelled `--destination`. The common misspelling `--destinantion` is accepted for compatibility, but scripts should use the canonical spelling.

Positional paths are also supported:

```bash
unpackr "~/Downloads" "~/Videos"
```

Source and destination must be provided together. Incomplete or conflicting path arguments fail with a usage error instead of falling into interactive mode.

If the installed launcher is unavailable, run `./unpackr.sh` from the repository checkout. It puts `src` on `PYTHONPATH`. On Windows, run `unpackr.bat`. Then reinstall with `uv tool install --reinstall .`.

## Safety

Unpackr deletes files; that is its job. The safeguards are there so it never deletes the *good* file:

- Removals are reversible by default: they go to `<source>/.unpackr-quarantine/<run_id>/` for 14 days. Undo a run with `unpackr restore latest --source "~/Downloads"`, list runs with `unpackr runs --source "~/Downloads"`, or set `delete_mode` to `trash` or `permanent`.
- A good archive set's volumes are removed only after it extracted cleanly (7-Zip checks every file's CRC). On a manual run, a set that cannot be unpacked (missing volume PAR2 could not rebuild, cut short, unreadable, password-protected) is junk: removed and listed for re-download. Problems with your machine rather than the download (disk full, timeout, 7-Zip missing) keep the set and list it under NEEDS ATTENTION.
- Damaged downloads are removed like any other junk and listed under DAMAGED, RE-DOWNLOAD.
- Releases with executables or shortcuts are treated as bait: nothing from them is moved.
- `Ctrl+C` finishes the current step and stops.

Policy details and limits: [docs/SAFETY.md](docs/SAFETY.md)

## Legal And Compliance Notice

Only use Unpackr on files you are allowed to handle.

You are responsible for following the laws, licenses, and rules that apply to your setup (including copyright, privacy, and retention requirements).

Unpackr moves files and removes files (to its quarantine by default, or permanently when configured). You are responsible for backups and for reviewing planned actions before live use.

This project is a technical tool, not legal advice, and is provided "as is." The license terms are summarized at the top of this README, in [`LICENSE`](LICENSE), and in the package metadata.

## Tooling And Exit Codes

- `unpackr`: processing pipeline (`unpackr runs`, `unpackr restore`, and `unpackr update [--check]` subcommands)
- `unpackr-doctor`: environment and dependency checks (`--version`, `--no-color`, `--json`, `-c`/`--config`, `-s`/`--source`)
- `vhealth`: post-run video health checks (Windows / Linux / macOS; prefers `ffmpeg`). Runs health validation before byte-exact duplicate matching, removes files through Unpackr's `delete_mode` (quarantine by default), and reports similar/copy-named files without deleting them. Without a terminal it answers delete prompts with No; use `--yes` or `--no` to decide up front, `--json` for a machine summary, `--no-color` for plain output
- Quality gate: `ruff`, `mypy`, `pyright`, `bandit`, `pytest`, `coverage`, `pre-commit`

Exit semantics:
- `unpackr-doctor`: `0` ready, `1` blocked
- `unpackr`: non-zero on validation/setup/processing failures (`3` when finished with items needing attention); `--json` emits a run summary with one item per file decision, and `--report FILE` writes them as JSON Lines
- `vhealth`: non-zero on invalid input/runtime errors (`vhealth --version` for package version)

Contracts: [Exit Codes](docs/EXIT_CODES.md) · [Doctor JSON](docs/DOCTOR_JSON.md) · [Preservation](docs/PRESERVATION.md) · [Benchmarks](docs/BENCHMARKS.md)

## Documentation

Detailed documentation is in [`docs/`](docs/README.md).

- [Docs Index](docs/README.md)
- [Roadmap](ROADMAP.md)
- [Platforms (Windows / Linux / macOS)](docs/PLATFORMS.md)
- [Configuration](docs/CONFIGURATION.md)
- [Safety](docs/SAFETY.md)
- [CLI Presentation](docs/CLI_PRESENTATION.md)
- [Troubleshooting](docs/TROUBLESHOOTING.md)
- [Technical Notes](docs/TECHNICAL.md)
- [Quality Gates](docs/QUALITY.md)
- [Build And Install](docs/BUILD.md)
- [Changelog](docs/CHANGELOG.md)
