# Technical Notes

Implementation-oriented details for maintainers.

## Architecture

```text
src/unpackr/
|-- cli.py                   # Main CLI orchestration
|-- doctor.py                # Environment and dependency diagnostics
|-- vhealth.py               # Destination video audit tool
|-- core/
|   |-- archive_processor.py
|   |-- config.py
|   |-- file_handler.py
|   |-- logger.py
|   |-- par2_index.py            # Pure-Python PAR 2.0 packet & SFV manifest parser
|   |-- safety_invariants.py
|   |-- structured_events.py
|   |-- tool_evidence.py         # Positive damage evidence classification (I11)
|   |-- verification_ledger.py   # SQLite WAL ledger for incremental vhealth
|   |-- video_processor.py
|   `-- write_activity.py
|-- utils/
|   |-- cli_render.py
|   |-- cli_prompts.py
|   |-- cli_runtime.py
|   |-- defensive.py
|   |-- dry_run_summary.py
|   |-- error_messages.py
|   |-- filesystem_policy.py
|   |-- platform_support.py
|   |-- progress.py
|   |-- safety.py
|   `-- system_check.py
scripts/
|   `-- benchmark_harness.py
tests/
```

## External Tool Boundary

Unpackr intentionally delegates archive/parity/media engine work to mature external tools.

- Required runtime tool: `7z` / `7zz` (`22.0+`, blocking if missing/too old)
- Recommended runtime tool: `par2` (`0.8.1+`, warning if missing/too old)
- Recommended runtime tool: `ffmpeg` (`4.4+`, warning if missing/too old)

Why:
- Lower defect surface for complex binary formats
- Better compatibility/performance than custom re-implementation
- Reliability work stays focused on orchestration and policy

## Platform Support

- Supported OS targets: Windows, Linux, macOS
- Shared policy lives in `src/unpackr/utils/platform_support.py`:
  - PATH-first tool candidate lists (plus Windows absolute fallbacks / Homebrew prefixes)
  - helper-process detection and termination
  - force-delete fallbacks (encoded PowerShell on Windows; guarded `rmtree` on POSIX)
  - package-manager install hints for doctor remediation
- Operator install recipes and launcher notes: `docs/PLATFORMS.md`
- Filename sanitization remains conservative so outputs stay portable across filesystems
- CLI presentation already degrades safely on non-Windows terminals (`docs/CLI_PRESENTATION.md`)

## Processing Flow

1. Pre-scan source tree and classify folders.
2. Process candidate folders:
   - PAR2 verify/repair
   - archive extraction
   - video validation
   - move healthy outputs
   - cleanup/removal with safety guards
3. Retry locked-folder deletions.
4. Final empty-folder cleanup pass.
5. Optional `vhealth` destination audit.

## Safety Model

- Fail-closed behavior for uncertain destructive operations
- Three-state OS writer probes (`src/unpackr/core/write_activity.py`: Windows `CreateFileW`, Linux `/proc` fd/fdinfo scan, batched POSIX `psutil`) run unconditionally at preflight and mutation boundaries regardless of mtime age
- Path and input validation before I/O operations
- Positive damage evidence (Invariant I11 in `src/unpackr/core/tool_evidence.py` and `safety_invariants.py`)
- Process-group / Job-Object supervision with stall detection and immediate first-`Ctrl+C` termination (`src/unpackr/utils/safety.py`)
- Directory `fsync` and `EXDEV`-safe temp-copy durability (`filesystem_policy.py`, `defensive.py`)
- Recursion/loop/runtime guards (`src/unpackr/utils/safety.py`)
- Retry + backoff for transient lock/permission failures
- Dry-run parity: decision logic is shared with live mode

## Quality Model

- CI quality gates:
  - `python -m ruff format --check .`
  - `python -m ruff check .`
  - `python -m mypy`
  - `python -m pyright`
  - `python -m bandit -c pyproject.toml -r src/unpackr`
  - `python -m pytest -q --cov --cov-fail-under=80`
- Tests are branch-focused on destructive-path safety and recovery behavior.
- `mypy --strict` and Pyright strict cover `src/unpackr`, with no per-module relaxations.
- Production modules use package imports directly rather than runtime `sys.path` mutation.
- `src/unpackr/cli.py` keeps orchestration responsibilities; prompt/presentation helper functions were extracted into `src/unpackr/utils/cli_prompts.py`.
- The full regression suite passes above the enforced `80%` coverage gate.
- CI matrix: Windows/Linux/macOS x Python `3.14`–`3.15`, with installed entry-point smoke checks on every lane.

## Developer Commands

```powershell
python -m ruff format --check .
python -m ruff check .
python -m mypy
python -m pyright
python -m bandit -c pyproject.toml -r src/unpackr
python -m pytest -q --cov --cov-fail-under=80
```
