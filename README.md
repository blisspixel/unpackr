# Unpackr

[![CI](https://github.com/blisspixel/unpackr/actions/workflows/quality.yml/badge.svg)](https://github.com/blisspixel/unpackr/actions/workflows/quality.yml)
[![Release](https://img.shields.io/badge/release-v1.11.3-2ea043)](https://github.com/blisspixel/unpackr/releases/tag/v1.11.3)
[![Python](https://img.shields.io/badge/python-3.14%E2%80%933.15-3776ab)](docs/BUILD.md)
[![OS](https://img.shields.io/badge/os-Windows%20%7C%20Linux%20%7C%20macOS-4c566a)](docs/PLATFORMS.md)
[![License](https://img.shields.io/badge/license-Apache%202.0-lightgrey)](LICENSE)

> **License:** Apache License 2.0 ([`LICENSE`](LICENSE)).

**Unpackr** turns a messy downloads folder (Usenet, torrents, or mixed archives) into a clean media library on **Windows, Linux, and macOS**. It repairs and unpacks archives, validates every video, moves healthy files to your destination, preserves music/photos/documents, and **removes the junk into a 14-day reversible quarantine**.

Point it at a downloads folder — not hand-curated folders — and run it by hand when you are ready to clean. Unfinished download markers (`.part`, `.!qB`), unextractable archives, and damaged videos are removed as junk, while any final-name video (`video_still_writing`) or archive (`archive_still_writing`) still held open or changing is kept for a later run.

<table>
  <tr>
    <td width="50%" align="center">
      <a href="docs/assets/unpackr-dashboard.png"><img src="docs/assets/unpackr-dashboard.png" alt="Unpackr live progress dashboard" width="100%"></a>
      <br><sub><b>Live Dashboard</b> — real-time progress, speed, and active target</sub>
    </td>
    <td width="50%" align="center">
      <a href="docs/assets/unpackr-summary.png"><img src="docs/assets/unpackr-summary.png" alt="Unpackr run receipt and quarantine undo" width="100%"></a>
      <br><sub><b>Run Receipt &amp; Undo</b> — 14-day quarantine and re-download list</sub>
    </td>
  </tr>
  <tr>
    <td width="50%" align="center">
      <a href="docs/assets/unpackr-doctor.png"><img src="docs/assets/unpackr-doctor.png" alt="unpackr-doctor system diagnostic" width="100%"></a>
      <br><sub><b>Preflight Check</b> — <code>unpackr-doctor</code> verifies tools, config, and disk</sub>
    </td>
    <td width="50%" align="center">
      <a href="docs/assets/unpackr-vhealth.png"><img src="docs/assets/unpackr-vhealth.png" alt="vhealth video library health check" width="100%"></a>
      <br><sub><b>Video Audit</b> — <code>vhealth</code> flags corrupt files, samples, and exact dupes</sub>
    </td>
  </tr>
</table>

*Illustrative terminal screenshots rendered from [`docs/assets/readme-mock.html`](docs/assets/readme-mock.html).*

## What It Does

- **Keeps what matters:** moves verified videos to your library with clean names, preserves music, photos, documents, unknown collections, and any final-name video (`video_still_writing`) or archive (`archive_still_writing`) still being written.
- **Repairs & unpacks:** handles single and multi-volume RAR, 7z, and ZIP sets, inspecting PAR 2.0 indexes and `.sfv` manifests for missing final volumes and obfuscated names and using PAR2 to repair damaged sets before extraction.
- **Cleans the mess:** removes samples, previews, trailers, corrupt/truncated videos, unfinished download markers, extracted archive volumes, `.par2`/`.nfo`/`.sfv` spam, bait executables, and empty folders.
- **Undo in one command:** removals go to `<source>/.unpackr-quarantine/<run_id>/` for 14 days by default (`unpackr restore latest --source "~/Downloads"`).

## Quick Start

**Prerequisites:** Python `3.14+` and [7-Zip](https://www.7-zip.org/) `25.01+` (`7zz`/`7z`, required); `par2` and `ffmpeg` recommended. See [Platform Setup](docs/PLATFORMS.md) for Windows, Debian/Ubuntu, Fedora, Arch, macOS, and no-root recipes.

```bash
# 1. Install into an isolated environment (uv auto-fetches Python 3.14+ on any OS)
uv tool install git+https://github.com/blisspixel/unpackr@v1.11.3
# or: pipx install git+https://github.com/blisspixel/unpackr@v1.11.3

# 2. Verify environment and tools before live runs
unpackr-doctor

# 3. Preview planned actions without changing files
unpackr --source "~/Downloads" --destination "~/Videos" --dry-run

# 4. Run live (Windows drive paths work the same way: "G:\Downloads" "G:\Videos")
unpackr --source "~/Downloads" --destination "~/Videos"
```

For a single quarantined file, follow the [local recovery recipe](skills/unpackr-recovery/SKILL.md). It checks for an occupied name, previews the exact run and verifies the restored bytes. After an [interrupted move](docs/SAFETY.md#after-an-interruption), inspect every affected run before clearing quarantine.

Common follow-ups: `--show-plan` (folder plan only), `--resume` (continue an interrupted run), `unpackr runs --source DIR` / `unpackr restore latest --source DIR` / `unpackr purge --source DIR --older-than 14` (quarantine undo and cleanup), and `unpackr update --check` (on-demand release check; no background phone-home). For source checkouts, virtualenvs, and contributor setup, see [Build & Install](docs/BUILD.md).

## Safety

Unpackr deletes junk by design; its safeguards ensure it never deletes the good file:

- **Reversible by default:** removals move to a 14-day quarantine folder (`delete_mode` also supports `trash` or `permanent`).
- **Fail-closed on machine errors:** archive volumes are removed only after CRC-verified extraction; disk-full, timeout, or missing-tool failures keep the set under `NEEDS ATTENTION` (exit code `3`).
- **Damaged vs. bait:** unextractable or corrupt downloads are removed and listed under `DAMAGED, RE-DOWNLOAD`; releases containing executables or shortcuts are treated as bait and nothing from them is moved.
- **Clean interruption:** first `Ctrl+C` terminates the active helper tool and stops safely (exit `0`) so you can continue later with `--resume`; a second `Ctrl+C` force-exits `1`.

Full safety contract, limits, and preservation rules: [Safety](docs/SAFETY.md) · [Preservation](docs/PRESERVATION.md)

## Included Tools

| Command | Purpose | Machine Output / Docs |
|---------|---------|-----------------------|
| `unpackr` | Repair, unpack, validate, move, clean, `runs`, `restore`, `purge`, `update` | `--json`, `--report FILE` · [Exit Codes](docs/EXIT_CODES.md) |
| `unpackr-doctor` | Runtime, external tool, config, filesystem, and target (`--source`, `--destination`) checks | `--json` (`0` ready / `1` blocked) · [Doctor JSON](docs/DOCTOR_JSON.md) |
| `vhealth` | Post-run corruption, resolution, sample, and hardlink-safe SHA-256 duplicate audit | `--incremental`, `--recheck`, `--json`, `--yes`/`--no` · [Platform Notes](docs/PLATFORMS.md#vhealth-notes) |

## Documentation

Full documentation lives in [`docs/`](docs/README.md):

| Guide | Covers |
|-------|--------|
| [Platforms](docs/PLATFORMS.md) | Windows / Linux / macOS tool installs, static `7zz`, launchers, NAS & SELinux/AppArmor |
| [Configuration](docs/CONFIGURATION.md) | Bundled `config.json` options, `tool_paths`, `delete_mode`, `output_layout`, thresholds |
| [Safety](docs/SAFETY.md) | Quarantine, restore, fail-closed limits, symlink/traversal defenses, security rules |
| [Preservation](docs/PRESERVATION.md) | Content preservation heuristics, `video_still_writing`, and `--resume` durability |
| [Exit Codes](docs/EXIT_CODES.md) | Exit status table (`0`/`1`/`2`/`3`), `--json` schema, `--report` JSONL, reason codes |
| [Doctor JSON](docs/DOCTOR_JSON.md) | `unpackr-doctor --json` schema and CI preflight usage |
| [CLI Presentation](docs/CLI_PRESENTATION.md) | Dashboard rendering, colour roles, `NO_COLOR`, and non-TTY/CI fallback |
| [Build & Install](docs/BUILD.md) | `uv`/`pipx`/venv installs, verified GitHub Releases, source launchers |
| [Quality Gates](docs/QUALITY.md) | Local & CI gates (`ruff`, `mypy --strict`, `pyright`, `bandit`, `pytest`, coverage) |
| [Troubleshooting](docs/TROUBLESHOOTING.md) | Common failures, blocked runs, and recovery steps |
| [Benchmarks](docs/BENCHMARKS.md) · [Technical](docs/TECHNICAL.md) | Micro-benchmark harness, architecture, and maintainer notes |
| [Roadmap](ROADMAP.md) · [Changelog](docs/CHANGELOG.md) | Release history and upcoming priorities |

## Legal And Compliance Notice

Only use Unpackr on files you are permitted to handle, and follow all laws, licenses, and retention policies that apply to your environment. Unpackr moves and removes files (to quarantine by default, or permanently when configured); maintain backups and preview with `--dry-run` before live runs. This software is a technical tool, not legal advice, and is provided "as is" under [`LICENSE`](LICENSE).
