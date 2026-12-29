# Authenticated wheel updates

Status for issue #80: the offline algorithm-agile manifest schema, trust root store, local enrollment and anti-rollback state, TLS 1.3 minimum enforcement, and offline qualification test suite are implemented. Live `unpackr update` behavior remains unchanged in legacy SHA-256 checksum mode until production offline root keys and a qualified cryptographic provider are rolled out.

## Trust today

Only an explicit update command checks GitHub. HTTPS fetches in `src/unpackr/utils/updater.py` enforce TLS 1.3 minimum (`ssl.TLSVersion.TLSv1_3`, failing closed if the runtime lacks TLS 1.3 support) alongside the trusted host allowlist, redirect validation, timeout, and byte-limit defenses.

The installer verifies the wheel against its selected SHA-256 sidecar or checksum list and the API digest when present. At least one source must verify. The wheel must have a single package metadata record and unambiguous name and version. The updater does not verify published build attestations yet. A release account able to replace the wheel and checksums remains trusted in legacy mode.

## Implemented offline foundation (issue #80)

Implemented with zero new runtime dependencies in `src/unpackr/utils/release_manifest.py`, `src/unpackr/utils/updater.py`, and `tests/test_release_manifest.py`:

- **Versioned release manifest (`unpackr.release-manifest.v1`):** binds `schema`, `package` (`"unpackr"`), `channel` (`"stable"`), `policy_id`, `version`, `tag` (`v{version}`), exact `wheel_filename`, `wheel_size`, multi-hash `digests` (`sha256`, `sha384`, `sha512`), RFC 3339 UTC `issued_at` and `expires_at`, monotonic `manifest_epoch`, and detached `signatures`. Strictly rejects unknown fields, duplicate JSON keys, missing policy IDs, malformed timestamps, and payloads larger than 1 MiB.
- **Independently provisioned trust roots (`unpackr.trust-roots.v1`):** offline threshold root store (`TrustRootStore`) defining `keys`, `threshold`, `revoked_key_ids`, and `allowed_policy_ids`. Aligned with CNSA 2.0, NIST IR 8547, and FIPS 204 wire lengths:
  - `ed25519` (RFC 8032): 32-byte public key, 64-byte signature.
  - `ml-dsa-87` (FIPS 204): 2,592-byte public key, 4,627-byte signature.
  - Rejects unknown suites, truncated/oversized/malformed hex, duplicate key IDs, revoked keys, and expired/inactive keys.
- **Monotonic policy ladder (`UpdatePolicyMode`):**
  - `legacy_checksum`: preserves existing SHA-256 verification before enrollment (`independent_publisher_authenticated=False`).
  - `hybrid_dual_anchor`: requires threshold-valid `ed25519` AND FIPS 204 `ml-dsa-87` signatures plus `SHA-256`, `SHA-384`, and `SHA-512` digest verification.
  - `pq_strict`: requires threshold-valid FIPS 204 `ml-dsa-87` signatures plus `SHA-256`, `SHA-384`, and `SHA-512` digest verification.
- **Persisted local enrollment & anti-rollback (`UpdateTrustState`):** stored outside any downloads tree via atomic temp-file + `fsync` + `os.replace`. Enforces strict anti-downgrade (neither a caller nor a network response can weaken policy or silently fall back to legacy mode once enrolled), version and epoch monotonicity, and same-version SHA-512 digest pinning for safe retry after an installer failure.
- **Fail-closed signature verifier boundary (`SignatureVerifier`):** defaults to `FailClosedUnavailableVerifier` (strictly refuses when no qualified verifier is configured -- never simulates a pass or falls back to legacy mode). Includes an optional stdlib-only `OpenSslCliVerifier` that probes for OpenSSL 3.5+ CLI and fails closed otherwise. No bespoke cryptography is implemented.
- **Atomic staging helper (`verify_and_stage_authenticated_update`):** verifies manifest, threshold signatures, multi-hash digests, wheel archive integrity (`verify_wheel_archive`), anti-rollback/pinning rules, and durable trust state replacement before installer invocation. Any failure removes all temporary staging files, skips installer invocation, and preserves prior accepted state untouched.

## Proposed production rollout

Use [The Update Framework](https://theupdateframework.io/docs/metadata/) concepts or a qualified cryptographic provider backed by offline threshold root keys held separately from release uploads. Put target signing under separate approval from the GitHub publishing job. Exercise threshold rotation with old and new roots before enabling authenticated enforcement for live users. Treat loss of the local trust cache as a recovery event requiring authenticated rebootstrap.

1. Keep existing checks in `legacy_checksum` mode until production root keys are provisioned. Require explicit local enrollment for authenticated mode during migration, persisted outside the downloads tree. Neither a release flag nor a network response may lower the policy.
2. Refresh signed metadata with expiration, epoch, and threshold checks using a qualified provider. Preserve trusted versions across restarts and reject stale or inconsistent manifests while retaining HTTPS TLS 1.3 minimum, host allowlist, redirect, deadline, and byte limits.
3. Bind the exact wheel filename, length, `SHA-256`, `SHA-384`, `SHA-512`, schema version, package, stable channel, release version, and policy ID. Introduce any future algorithm transition only after provider qualification and an authorized policy transition. No bespoke cryptography.
4. Require a release newer than the installed version and at least as new as the highest authenticated accepted version. Pin that version to its SHA-512 digest to permit safe retry after installer failure. Serialize updates, durably replace accepted state before installer invocation, and stop on any state error.
5. Stage privately and retain current archive, identity, and checksum checks. On failed verification remove temporary files and report the failed step. Never retry in legacy mode. Leave normal extraction strictly offline.

## Offline qualification coverage

Covered in `tests/test_release_manifest.py` using synthetic wheels, test-only keys, a controlled clock, and a recording installer across all policy scenarios:

| Experiment | Expected result |
| --- | --- |
| Valid legacy update before enrollment, valid `hybrid_dual_anchor` / `pq_strict` update after enrollment | Exactly one matching installer invocation per run |
| Check only, no newer version, or cancelled | No installation |
| Wrong key or target, revoked key, missing or malformed/wrong-length signatures, missing threshold, expired manifest or key | Refuse before installation and remove temp files |
| Unknown or removed policy ID, unsupported suite, stripped PQ signature, missing manifest after enrollment, downgrade request | Refuse with zero fallback to legacy mode |
| Older epoch, older release, same version with changed bytes (pin mismatch), interrupted state write | Refuse, remove temp files, and preserve prior accepted state |
| Threshold root rotation (old to new root), failed installer then identical retry | Verify again under current trust policy |

## Runtime TLS probe and honest non-claims

- `inspect_tls_capabilities()` in `src/unpackr/utils/updater.py` probes local Python and OpenSSL TLS 1.3 support offline without making network calls.
- An offline Windows Python `3.15.3` probe reported `OpenSSL 3.5.10 1 Dec 2026` with `HAS_TLSv1_3=True` and `minimum_version_enforced="TLSv1.3"`.
- **Explicit non-claims:**
  - No production signing keys or live authenticated update fetches are shipped yet.
  - No FIPS 140-3 or FIPS 204 module validation/certification is claimed (`fips_validation_claimed=False`).
  - No negotiated post-quantum TLS key exchange is claimed from local capability or HTTPS alone (`pq_kex_negotiated=None`, `pq_transport_claimed=False`).
