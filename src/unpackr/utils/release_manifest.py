"""Offline algorithm-agile authenticated update manifest schema and verifier.

Implements the offline qualification foundation for issue #80 and
``docs/UPDATE_POLICY.md`` with zero new runtime dependencies:

- Versioned manifest schema (``unpackr.release-manifest.v1``) binding package,
  channel, policy ID, version, tag, wheel filename, byte size, SHA-256/384/512
  digests, RFC 3339 UTC validity window, monotonic epoch, and detached signatures.
- Independently provisioned threshold trust roots (``unpackr.trust-roots.v1``)
  enforcing canonical Ed25519 (32 B key / 64 B sig) and FIPS 204 ML-DSA-87
  (2,592 B key / 4,627 B sig) wire lengths plus RFC 10073 section 9.3 key
  separation (no duplicate raw public keys, no shared 32-byte Ed25519/ML-DSA-87
  rho prefix, no duplicate signatures, disjoint classical/PQ signers).
- Local enrollment and anti-rollback state (``UpdateTrustState``) persisted
  atomically outside any downloads tree with strict anti-downgrade enforcement.
- Fail-closed ``SignatureVerifier`` protocol (defaulting to
  ``FailClosedUnavailableVerifier`` / ``UnavailableCryptoProvider``; optional
  ``OpenSslCliSignatureVerifier`` probing OpenSSL 3.5+ CLI version and actual
  ``ML-DSA-87`` / ``ED25519`` signature-algorithm support, never inventing
  bespoke cryptography or claiming FIPS certification or PQ transport).

This module performs no live network calls and ships no production signing keys.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import StrEnum
from pathlib import Path
from typing import Any, Protocol, cast, runtime_checkable

from unpackr.utils.filesystem_policy import fsync_dir, is_linklike
from unpackr.utils.platform_support import safe_which
from unpackr.utils.updater import (
    UpdateError,
    parse_version,
    verify_sha256,
    verify_wheel_archive,
)

MANIFEST_SCHEMA_VERSION = "unpackr.release-manifest.v1"
TRUST_ROOTS_SCHEMA_VERSION = "unpackr.trust-roots.v1"
TRUST_STATE_SCHEMA_VERSION = "unpackr.update-trust-state.v1"

EXPECTED_PACKAGE = "unpackr"
EXPECTED_CHANNEL = "stable"

MAX_MANIFEST_BYTES = 1024 * 1024  # 1 MiB hard ceiling
MAX_TRUST_ROOTS_BYTES = 1024 * 1024  # 1 MiB hard ceiling
MAX_TRUST_STATE_BYTES = 256 * 1024  # 256 KiB hard ceiling
MAX_WHEEL_BYTES = 50 * 1024 * 1024  # 50 MiB ceiling aligned with updater downloads

SUPPORTED_SIGNATURE_ALGORITHMS: frozenset[str] = frozenset({"ed25519", "ml-dsa-87"})
PUBLIC_KEY_LENGTHS: dict[str, int] = {
    "ed25519": 32,
    "ml-dsa-87": 2592,  # FIPS 204 ML-DSA-87 canonical public key length
}
SIGNATURE_LENGTHS: dict[str, int] = {
    "ed25519": 64,
    "ml-dsa-87": 4627,  # FIPS 204 ML-DSA-87 canonical signature length
}
DIGEST_HEX_LENGTHS: dict[str, int] = {
    "sha256": 64,
    "sha384": 96,
    "sha512": 128,
}

# Standard ASN.1 SubjectPublicKeyInfo (SPKI) DER prefixes for wrapping raw public keys
# when delegating verification to OpenSSL 3.5+ CLI (RFC 8410 Ed25519, NIST FIPS 204
# OID 2.16.840.1.101.3.4.3.19 for ML-DSA-87).
_SPKI_DER_PREFIXES: dict[str, bytes] = {
    "ed25519": bytes.fromhex("302a300506032b6570032100"),
    "ml-dsa-87": bytes.fromhex("30820a32300b060960864801650304031303820a2100"),
}

_LOWER_HEX_RE = re.compile(r"^[0-9a-f]+$")
_RFC3339_UTC_RE = re.compile(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?(?:Z|\+00:00)$")
_OPENSSL_VERSION_RE = re.compile(r"OpenSSL\s+(\d+)\.(\d+)\.(\d+)")
_OPENSSL_SIG_ALG_PATTERNS: dict[str, re.Pattern[str]] = {
    "ed25519": re.compile(r"(?<![A-Za-z0-9._-])(?:ED25519|1\.3\.101\.112)(?![A-Za-z0-9._-])", re.IGNORECASE),
    "ml-dsa-87": re.compile(
        r"(?<![A-Za-z0-9._-])(?:ML-DSA-87|id-ml-dsa-87|MLDSA87|2\.16\.840\.1\.101\.3\.4\.3\.19)(?![A-Za-z0-9._-])",
        re.IGNORECASE,
    ),
}
_SEMVER_EXACT_RE = re.compile(r"^\d+\.\d+\.\d+$")

_MANIFEST_FIELDS: frozenset[str] = frozenset(
    {
        "schema",
        "package",
        "channel",
        "policy_id",
        "version",
        "tag",
        "wheel_filename",
        "wheel_size",
        "digests",
        "issued_at",
        "expires_at",
        "manifest_epoch",
        "signatures",
    }
)
_DIGEST_FIELDS: frozenset[str] = frozenset({"sha256", "sha384", "sha512"})
_SIGNATURE_FIELDS: frozenset[str] = frozenset({"key_id", "algorithm", "signature_hex"})
_TRUST_ROOTS_FIELDS: frozenset[str] = frozenset(
    {
        "schema",
        "keys",
        "threshold",
        "revoked_key_ids",
        "allowed_policy_ids",
    }
)
_TRUSTED_KEY_FIELDS: frozenset[str] = frozenset(
    {
        "key_id",
        "algorithm",
        "public_key_hex",
        "not_before",
        "not_after",
    }
)
_TRUST_STATE_FIELDS: frozenset[str] = frozenset(
    {
        "schema",
        "policy_mode",
        "highest_accepted_version",
        "highest_manifest_epoch",
        "pinned_version",
        "pinned_sha512",
        "enrolled_at",
        "updated_at",
    }
)

_STATE_LOCKS: dict[str, threading.RLock] = {}
_STATE_LOCKS_GUARD = threading.Lock()


class ManifestVerificationError(UpdateError):
    """Raised when authenticated update manifest, trust root, or state checks fail."""

    def __init__(self, message: str, *, step: str = "manifest") -> None:
        super().__init__(message)
        self.step = step


class UpdatePolicyMode(StrEnum):
    """Local update trust policy mode, ordered monotonically from weakest to strongest."""

    LEGACY_CHECKSUM = "legacy_checksum"
    HYBRID_DUAL_ANCHOR = "hybrid_dual_anchor"
    PQ_STRICT = "pq_strict"


_POLICY_RANK: dict[UpdatePolicyMode, int] = {
    UpdatePolicyMode.LEGACY_CHECKSUM: 0,
    UpdatePolicyMode.HYBRID_DUAL_ANCHOR: 1,
    UpdatePolicyMode.PQ_STRICT: 2,
}


def is_policy_downgrade(current: UpdatePolicyMode, target: UpdatePolicyMode) -> bool:
    """Return True when ``target`` weakens ``current`` trust policy."""
    return _POLICY_RANK[target] < _POLICY_RANK[current]


def _state_lock_for(path: Path) -> threading.RLock:
    key = str(Path(path).resolve(strict=False))
    with _STATE_LOCKS_GUARD:
        lock = _STATE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _STATE_LOCKS[key] = lock
        return lock


def _parse_strict_json_object(
    raw: bytes | str,
    *,
    max_bytes: int,
    label: str,
    step: str,
) -> dict[str, Any]:
    """Decode UTF-8 JSON object rejecting oversized payloads and duplicate keys."""
    raw_bytes = raw.encode("utf-8") if isinstance(raw, str) else raw
    if len(raw_bytes) > max_bytes:
        raise ManifestVerificationError(
            f"{label} exceeded {max_bytes} byte limit ({len(raw_bytes)} bytes)",
            step=step,
        )
    try:
        text = raw_bytes.decode("utf-8")
    except UnicodeDecodeError as exc:
        raise ManifestVerificationError(f"{label} is not valid UTF-8: {exc}", step=step) from exc

    def _reject_duplicates(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
        result: dict[str, Any] = {}
        for key, value in pairs:
            if key in result:
                raise ManifestVerificationError(f"Duplicate JSON key {key!r} in {label}", step=step)
            result[key] = value
        return result

    try:
        parsed: object = json.loads(text, object_pairs_hook=_reject_duplicates)
    except ManifestVerificationError:
        raise
    except (json.JSONDecodeError, RecursionError, ValueError) as exc:
        raise ManifestVerificationError(f"Malformed JSON in {label}: {exc}", step=step) from exc

    if not isinstance(parsed, dict):
        raise ManifestVerificationError(f"{label} must be a JSON object", step=step)
    return cast("dict[str, Any]", parsed)


def _check_exact_keys(
    mapping: dict[str, Any],
    required: frozenset[str],
    *,
    label: str,
    step: str,
) -> None:
    keys = set(mapping.keys())
    unknown = sorted(keys - required)
    if unknown:
        raise ManifestVerificationError(
            f"Unknown field(s) in {label}: {', '.join(unknown)}",
            step=step,
        )
    missing = sorted(required - keys)
    if missing:
        raise ManifestVerificationError(
            f"Missing required field(s) in {label}: {', '.join(missing)}",
            step=step,
        )


def _require_non_empty_str(value: object, *, field_name: str, step: str) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ManifestVerificationError(f"Field {field_name!r} must be a non-empty string", step=step)
    if value != value.strip():
        raise ManifestVerificationError(
            f"Field {field_name!r} must not have leading or trailing whitespace",
            step=step,
        )
    return value


def _require_int(value: object, *, field_name: str, minimum: int, step: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int):
        raise ManifestVerificationError(f"Field {field_name!r} must be an integer", step=step)
    if value < minimum:
        raise ManifestVerificationError(f"Field {field_name!r} must be >= {minimum}", step=step)
    return value


def _require_lower_hex(
    value: object,
    *,
    expected_bytes: int,
    field_name: str,
    step: str,
) -> str:
    if not isinstance(value, str):
        raise ManifestVerificationError(f"Field {field_name!r} must be a lowercase hex string", step=step)
    expected_hex_len = expected_bytes * 2
    if len(value) != expected_hex_len or not _LOWER_HEX_RE.match(value):
        raise ManifestVerificationError(
            f"Field {field_name!r} must be {expected_hex_len} lowercase hex chars ({expected_bytes} bytes)",
            step=step,
        )
    return value


def parse_rfc3339_utc(value: object, *, field_name: str, step: str = "timestamp") -> datetime:
    """Parse an RFC 3339 UTC timestamp string into a timezone-aware UTC ``datetime``."""
    text = _require_non_empty_str(value, field_name=field_name, step=step)
    if not _RFC3339_UTC_RE.match(text):
        raise ManifestVerificationError(
            f"Field {field_name!r} must be an RFC 3339 UTC timestamp (got {text!r})",
            step=step,
        )
    normalized = text[:-1] + "+00:00" if text.endswith("Z") else text
    try:
        dt = datetime.fromisoformat(normalized)
    except ValueError as exc:
        raise ManifestVerificationError(
            f"Field {field_name!r} has invalid calendar timestamp {text!r}",
            step=step,
        ) from exc
    return dt.astimezone(UTC)


def format_rfc3339_utc(dt: datetime) -> str:
    """Format a timezone-aware ``datetime`` as canonical RFC 3339 UTC with ``Z`` suffix."""
    utc_dt = dt.astimezone(UTC).replace(microsecond=0)
    return utc_dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _validate_wheel_filename(filename: str, version: str) -> str:
    if "/" in filename or "\\" in filename or Path(filename).name != filename:
        raise ManifestVerificationError(
            f"wheel_filename must be a bare filename without path separators: {filename!r}",
            step="manifest",
        )
    wheel_re = re.compile(rf"^unpackr-{re.escape(version)}-[A-Za-z0-9._-]+-[A-Za-z0-9._-]+-[A-Za-z0-9._-]+\.whl$")
    if not wheel_re.match(filename):
        raise ManifestVerificationError(
            f"wheel_filename {filename!r} does not match canonical Unpackr wheel format for version {version!r}",
            step="manifest",
        )
    return filename


@dataclass(frozen=True)
class ArtifactDigests:
    """Cryptographic digests binding a release wheel across SHA-256, SHA-384, and SHA-512."""

    sha256: str
    sha384: str
    sha512: str

    def __post_init__(self) -> None:
        _require_lower_hex(self.sha256, expected_bytes=32, field_name="digests.sha256", step="digest")
        _require_lower_hex(self.sha384, expected_bytes=48, field_name="digests.sha384", step="digest")
        _require_lower_hex(self.sha512, expected_bytes=64, field_name="digests.sha512", step="digest")

    @classmethod
    def from_dict(cls, data: object) -> ArtifactDigests:
        if not isinstance(data, dict):
            raise ManifestVerificationError("Field 'digests' must be a JSON object", step="manifest")
        mapping = cast("dict[str, Any]", data)
        _check_exact_keys(mapping, _DIGEST_FIELDS, label="digests", step="manifest")
        return cls(
            sha256=_require_lower_hex(mapping["sha256"], expected_bytes=32, field_name="digests.sha256", step="digest"),
            sha384=_require_lower_hex(mapping["sha384"], expected_bytes=48, field_name="digests.sha384", step="digest"),
            sha512=_require_lower_hex(mapping["sha512"], expected_bytes=64, field_name="digests.sha512", step="digest"),
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "sha256": self.sha256,
            "sha384": self.sha384,
            "sha512": self.sha512,
        }


def compute_file_digests(file_path: Path) -> ArtifactDigests:
    """Compute SHA-256, SHA-384, and SHA-512 digests of ``file_path`` in one streaming pass."""
    h256 = hashlib.sha256()
    h384 = hashlib.sha384()
    h512 = hashlib.sha512()
    with file_path.open("rb") as fh:
        while True:
            chunk = fh.read(64 * 1024)
            if not chunk:
                break
            h256.update(chunk)
            h384.update(chunk)
            h512.update(chunk)
    return ArtifactDigests(
        sha256=h256.hexdigest().lower(),
        sha384=h384.hexdigest().lower(),
        sha512=h512.hexdigest().lower(),
    )


def compute_bytes_digests(payload: bytes) -> ArtifactDigests:
    """Compute SHA-256, SHA-384, and SHA-512 digests of an in-memory byte buffer."""
    return ArtifactDigests(
        sha256=hashlib.sha256(payload).hexdigest().lower(),
        sha384=hashlib.sha384(payload).hexdigest().lower(),
        sha512=hashlib.sha512(payload).hexdigest().lower(),
    )


@dataclass(frozen=True)
class ManifestSignature:
    """Detached signature entry bound to a key ID and strict wire length."""

    key_id: str
    algorithm: str
    signature_hex: str

    def __post_init__(self) -> None:
        _require_non_empty_str(self.key_id, field_name="signature.key_id", step="signature")
        if self.algorithm not in SUPPORTED_SIGNATURE_ALGORITHMS:
            raise ManifestVerificationError(
                f"Unsupported signature algorithm {self.algorithm!r}",
                step="algorithm",
            )
        expected_len = SIGNATURE_LENGTHS[self.algorithm]
        _require_lower_hex(
            self.signature_hex,
            expected_bytes=expected_len,
            field_name=f"signature[{self.key_id}].signature_hex",
            step="signature",
        )

    @property
    def signature_bytes(self) -> bytes:
        return bytes.fromhex(self.signature_hex)

    @classmethod
    def from_dict(cls, data: object) -> ManifestSignature:
        if not isinstance(data, dict):
            raise ManifestVerificationError("Each signature entry must be a JSON object", step="signature")
        mapping = cast("dict[str, Any]", data)
        _check_exact_keys(mapping, _SIGNATURE_FIELDS, label="signature", step="signature")
        key_id = _require_non_empty_str(mapping["key_id"], field_name="signature.key_id", step="signature")
        algorithm = _require_non_empty_str(mapping["algorithm"], field_name="signature.algorithm", step="algorithm")
        if algorithm not in SUPPORTED_SIGNATURE_ALGORITHMS:
            raise ManifestVerificationError(
                f"Unsupported signature algorithm {algorithm!r}",
                step="algorithm",
            )
        sig_hex = _require_lower_hex(
            mapping["signature_hex"],
            expected_bytes=SIGNATURE_LENGTHS[algorithm],
            field_name=f"signature[{key_id}].signature_hex",
            step="signature",
        )
        return cls(key_id=key_id, algorithm=algorithm, signature_hex=sig_hex)

    def to_dict(self) -> dict[str, str]:
        return {
            "key_id": self.key_id,
            "algorithm": self.algorithm,
            "signature_hex": self.signature_hex,
        }


@dataclass(frozen=True)
class ReleaseManifest:
    """Algorithm-agile release manifest adhering to ``unpackr.release-manifest.v1``."""

    schema: str
    package: str
    channel: str
    policy_id: str
    version: str
    tag: str
    wheel_filename: str
    wheel_size: int
    digests: ArtifactDigests
    issued_at: str
    expires_at: str
    manifest_epoch: int
    signatures: tuple[ManifestSignature, ...]

    def __post_init__(self) -> None:
        if self.schema != MANIFEST_SCHEMA_VERSION:
            raise ManifestVerificationError(
                f"Unsupported manifest schema {self.schema!r}; expected {MANIFEST_SCHEMA_VERSION!r}",
                step="manifest",
            )
        if self.package != EXPECTED_PACKAGE:
            raise ManifestVerificationError(
                f"Unexpected manifest package {self.package!r}; expected {EXPECTED_PACKAGE!r}",
                step="manifest",
            )
        if self.channel != EXPECTED_CHANNEL:
            raise ManifestVerificationError(
                f"Unexpected manifest channel {self.channel!r}; expected {EXPECTED_CHANNEL!r}",
                step="manifest",
            )
        _require_non_empty_str(self.policy_id, field_name="policy_id", step="policy")
        if not _SEMVER_EXACT_RE.match(self.version):
            raise ManifestVerificationError(
                f"Manifest version must be strict semver X.Y.Z (got {self.version!r})",
                step="manifest",
            )
        expected_tag = f"v{self.version}"
        if self.tag != expected_tag:
            raise ManifestVerificationError(
                f"Manifest tag {self.tag!r} does not match expected {expected_tag!r}",
                step="manifest",
            )
        _validate_wheel_filename(self.wheel_filename, self.version)
        _require_int(self.wheel_size, field_name="wheel_size", minimum=1, step="manifest")
        if self.wheel_size > MAX_WHEEL_BYTES:
            raise ManifestVerificationError(
                f"Manifest wheel_size {self.wheel_size} exceeds {MAX_WHEEL_BYTES} byte limit",
                step="manifest",
            )
        issued_dt = parse_rfc3339_utc(self.issued_at, field_name="issued_at", step="timestamp")
        expires_dt = parse_rfc3339_utc(self.expires_at, field_name="expires_at", step="timestamp")
        if expires_dt <= issued_dt:
            raise ManifestVerificationError(
                "Manifest expires_at must be strictly later than issued_at",
                step="timestamp",
            )
        _require_int(self.manifest_epoch, field_name="manifest_epoch", minimum=1, step="manifest")

        seen_keys: set[str] = set()
        seen_sig_hex: dict[str, str] = {}
        for sig in self.signatures:
            if sig.key_id in seen_keys:
                raise ManifestVerificationError(
                    f"Duplicate signature entry for key_id {sig.key_id!r}",
                    step="signature",
                )
            if sig.signature_hex in seen_sig_hex:
                raise ManifestVerificationError(
                    f"RFC 10073 section 9.3 violation: duplicate raw signature bytes shared between "
                    f"key_id {seen_sig_hex[sig.signature_hex]!r} and {sig.key_id!r}",
                    step="signature",
                )
            seen_keys.add(sig.key_id)
            seen_sig_hex[sig.signature_hex] = sig.key_id

    def unsigned_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "package": self.package,
            "channel": self.channel,
            "policy_id": self.policy_id,
            "version": self.version,
            "tag": self.tag,
            "wheel_filename": self.wheel_filename,
            "wheel_size": self.wheel_size,
            "digests": self.digests.to_dict(),
            "issued_at": self.issued_at,
            "expires_at": self.expires_at,
            "manifest_epoch": self.manifest_epoch,
        }

    def to_dict(self) -> dict[str, Any]:
        payload = self.unsigned_dict()
        payload["signatures"] = [sig.to_dict() for sig in self.signatures]
        return payload

    def to_json_bytes(self) -> bytes:
        return (json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReleaseManifest:
        _check_exact_keys(data, _MANIFEST_FIELDS, label="release manifest", step="manifest")
        raw_sigs = data["signatures"]
        if not isinstance(raw_sigs, list):
            raise ManifestVerificationError("Field 'signatures' must be a JSON list", step="signature")
        sigs = tuple(ManifestSignature.from_dict(item) for item in cast("list[object]", raw_sigs))
        return cls(
            schema=_require_non_empty_str(data["schema"], field_name="schema", step="manifest"),
            package=_require_non_empty_str(data["package"], field_name="package", step="manifest"),
            channel=_require_non_empty_str(data["channel"], field_name="channel", step="manifest"),
            policy_id=_require_non_empty_str(data["policy_id"], field_name="policy_id", step="policy"),
            version=_require_non_empty_str(data["version"], field_name="version", step="manifest"),
            tag=_require_non_empty_str(data["tag"], field_name="tag", step="manifest"),
            wheel_filename=_require_non_empty_str(data["wheel_filename"], field_name="wheel_filename", step="manifest"),
            wheel_size=_require_int(data["wheel_size"], field_name="wheel_size", minimum=1, step="manifest"),
            digests=ArtifactDigests.from_dict(data["digests"]),
            issued_at=_require_non_empty_str(data["issued_at"], field_name="issued_at", step="timestamp"),
            expires_at=_require_non_empty_str(data["expires_at"], field_name="expires_at", step="timestamp"),
            manifest_epoch=_require_int(
                data["manifest_epoch"], field_name="manifest_epoch", minimum=1, step="manifest"
            ),
            signatures=sigs,
        )

    @classmethod
    def from_bytes(cls, raw: bytes) -> ReleaseManifest:
        data = _parse_strict_json_object(
            raw,
            max_bytes=MAX_MANIFEST_BYTES,
            label="release manifest",
            step="manifest",
        )
        return cls.from_dict(data)


def canonical_manifest_payload(manifest: ReleaseManifest | dict[str, Any]) -> bytes:
    """Return the domain-separated canonical byte payload covered by manifest signatures."""
    unsigned = manifest.unsigned_dict() if isinstance(manifest, ReleaseManifest) else dict(manifest)
    unsigned.pop("signatures", None)
    body = json.dumps(unsigned, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return f"{MANIFEST_SCHEMA_VERSION}\n".encode("ascii") + body


@dataclass(frozen=True)
class TrustedRootKey:
    """Offline threshold root key entry inside a ``TrustRootStore``."""

    key_id: str
    algorithm: str
    public_key_hex: str
    not_before: str
    not_after: str

    def __post_init__(self) -> None:
        _require_non_empty_str(self.key_id, field_name="root_key.key_id", step="trust_roots")
        if self.algorithm not in SUPPORTED_SIGNATURE_ALGORITHMS:
            raise ManifestVerificationError(
                f"Unsupported trust root key algorithm {self.algorithm!r}",
                step="algorithm",
            )
        _require_lower_hex(
            self.public_key_hex,
            expected_bytes=PUBLIC_KEY_LENGTHS[self.algorithm],
            field_name=f"root_key[{self.key_id}].public_key_hex",
            step="trust_roots",
        )
        nb = parse_rfc3339_utc(self.not_before, field_name="root_key.not_before", step="trust_roots")
        na = parse_rfc3339_utc(self.not_after, field_name="root_key.not_after", step="trust_roots")
        if na <= nb:
            raise ManifestVerificationError(
                f"Root key {self.key_id!r} not_after must be strictly later than not_before",
                step="trust_roots",
            )

    @property
    def public_key_bytes(self) -> bytes:
        return bytes.fromhex(self.public_key_hex)

    def is_active_at(self, now: datetime) -> bool:
        now_utc = now.astimezone(UTC)
        nb = parse_rfc3339_utc(self.not_before, field_name="root_key.not_before", step="trust_roots")
        na = parse_rfc3339_utc(self.not_after, field_name="root_key.not_after", step="trust_roots")
        return nb <= now_utc < na

    @classmethod
    def from_dict(cls, data: object) -> TrustedRootKey:
        if not isinstance(data, dict):
            raise ManifestVerificationError("Each trust root key must be a JSON object", step="trust_roots")
        mapping = cast("dict[str, Any]", data)
        _check_exact_keys(mapping, _TRUSTED_KEY_FIELDS, label="trust root key", step="trust_roots")
        key_id = _require_non_empty_str(mapping["key_id"], field_name="root_key.key_id", step="trust_roots")
        algorithm = _require_non_empty_str(mapping["algorithm"], field_name="root_key.algorithm", step="algorithm")
        if algorithm not in SUPPORTED_SIGNATURE_ALGORITHMS:
            raise ManifestVerificationError(
                f"Unsupported trust root key algorithm {algorithm!r}",
                step="algorithm",
            )
        pub_hex = _require_lower_hex(
            mapping["public_key_hex"],
            expected_bytes=PUBLIC_KEY_LENGTHS[algorithm],
            field_name=f"root_key[{key_id}].public_key_hex",
            step="trust_roots",
        )
        return cls(
            key_id=key_id,
            algorithm=algorithm,
            public_key_hex=pub_hex,
            not_before=_require_non_empty_str(
                mapping["not_before"], field_name="root_key.not_before", step="trust_roots"
            ),
            not_after=_require_non_empty_str(mapping["not_after"], field_name="root_key.not_after", step="trust_roots"),
        )

    def to_dict(self) -> dict[str, str]:
        return {
            "key_id": self.key_id,
            "algorithm": self.algorithm,
            "public_key_hex": self.public_key_hex,
            "not_before": self.not_before,
            "not_after": self.not_after,
        }


@dataclass(frozen=True)
class TrustRootStore:
    """Independently provisioned offline trust root store (``unpackr.trust-roots.v1``)."""

    schema: str
    keys: tuple[TrustedRootKey, ...]
    threshold: int
    revoked_key_ids: frozenset[str]
    allowed_policy_ids: frozenset[str]

    def __post_init__(self) -> None:
        if self.schema != TRUST_ROOTS_SCHEMA_VERSION:
            raise ManifestVerificationError(
                f"Unsupported trust roots schema {self.schema!r}; expected {TRUST_ROOTS_SCHEMA_VERSION!r}",
                step="trust_roots",
            )
        if not self.keys:
            raise ManifestVerificationError("TrustRootStore must contain at least one root key", step="trust_roots")
        seen_ids: set[str] = set()
        seen_pubkeys: dict[bytes, str] = {}
        ed25519_prefixes: dict[bytes, str] = {}
        mldsa_prefixes: dict[bytes, str] = {}
        for key in self.keys:
            if key.key_id in seen_ids:
                raise ManifestVerificationError(f"Duplicate root key_id {key.key_id!r}", step="trust_roots")
            pub_bytes = key.public_key_bytes
            if pub_bytes in seen_pubkeys:
                raise ManifestVerificationError(
                    f"RFC 10073 section 9.3 key separation violation: duplicate raw public key bytes "
                    f"shared between root keys {seen_pubkeys[pub_bytes]!r} and {key.key_id!r}",
                    step="trust_roots",
                )
            seen_ids.add(key.key_id)
            seen_pubkeys[pub_bytes] = key.key_id
            prefix32 = pub_bytes[:32]
            if key.algorithm == "ed25519":
                if prefix32 in mldsa_prefixes:
                    raise ManifestVerificationError(
                        f"RFC 10073 section 9.3 key separation violation: Ed25519 root {key.key_id!r} "
                        f"and ML-DSA-87 root {mldsa_prefixes[prefix32]!r} share identical 32-byte key/rho material",
                        step="trust_roots",
                    )
                ed25519_prefixes[prefix32] = key.key_id
            elif key.algorithm == "ml-dsa-87":
                if prefix32 in ed25519_prefixes:
                    raise ManifestVerificationError(
                        f"RFC 10073 section 9.3 key separation violation: ML-DSA-87 root {key.key_id!r} "
                        f"and Ed25519 root {ed25519_prefixes[prefix32]!r} share identical 32-byte key/rho material",
                        step="trust_roots",
                    )
                mldsa_prefixes[prefix32] = key.key_id
        _require_int(self.threshold, field_name="threshold", minimum=1, step="trust_roots")
        if not self.allowed_policy_ids:
            raise ManifestVerificationError(
                "TrustRootStore must define at least one allowed policy ID",
                step="trust_roots",
            )
        for policy_id in self.allowed_policy_ids:
            _require_non_empty_str(policy_id, field_name="allowed_policy_ids[]", step="trust_roots")
        for revoked in self.revoked_key_ids:
            _require_non_empty_str(revoked, field_name="revoked_key_ids[]", step="trust_roots")

    def get_key(self, key_id: str) -> TrustedRootKey | None:
        for key in self.keys:
            if key.key_id == key_id:
                return key
        return None

    def is_revoked(self, key_id: str) -> bool:
        return key_id in self.revoked_key_ids

    @property
    def revoked_public_keys(self) -> frozenset[bytes]:
        """Return raw public key bytes belonging to any revoked root key in this store."""
        return frozenset(key.public_key_bytes for key in self.keys if key.key_id in self.revoked_key_ids)

    def is_public_key_revoked(self, public_key: bytes) -> bool:
        return public_key in self.revoked_public_keys

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "keys": [key.to_dict() for key in self.keys],
            "threshold": self.threshold,
            "revoked_key_ids": sorted(self.revoked_key_ids),
            "allowed_policy_ids": sorted(self.allowed_policy_ids),
        }

    def to_json_bytes(self) -> bytes:
        return (json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TrustRootStore:
        _check_exact_keys(data, _TRUST_ROOTS_FIELDS, label="trust root store", step="trust_roots")
        raw_keys = data["keys"]
        if not isinstance(raw_keys, list):
            raise ManifestVerificationError("Field 'keys' must be a JSON list", step="trust_roots")
        keys = tuple(TrustedRootKey.from_dict(item) for item in cast("list[object]", raw_keys))

        raw_revoked = data["revoked_key_ids"]
        if not isinstance(raw_revoked, list):
            raise ManifestVerificationError("Field 'revoked_key_ids' must be a JSON list", step="trust_roots")
        revoked = frozenset(
            _require_non_empty_str(item, field_name="revoked_key_ids[]", step="trust_roots")
            for item in cast("list[object]", raw_revoked)
        )

        raw_policies = data["allowed_policy_ids"]
        if not isinstance(raw_policies, list):
            raise ManifestVerificationError("Field 'allowed_policy_ids' must be a JSON list", step="trust_roots")
        allowed_policies = frozenset(
            _require_non_empty_str(item, field_name="allowed_policy_ids[]", step="trust_roots")
            for item in cast("list[object]", raw_policies)
        )

        return cls(
            schema=_require_non_empty_str(data["schema"], field_name="schema", step="trust_roots"),
            keys=keys,
            threshold=_require_int(data["threshold"], field_name="threshold", minimum=1, step="trust_roots"),
            revoked_key_ids=revoked,
            allowed_policy_ids=allowed_policies,
        )

    @classmethod
    def from_bytes(cls, raw: bytes) -> TrustRootStore:
        data = _parse_strict_json_object(
            raw,
            max_bytes=MAX_TRUST_ROOTS_BYTES,
            label="trust root store",
            step="trust_roots",
        )
        return cls.from_dict(data)

    @classmethod
    def from_file(cls, path: Path) -> TrustRootStore:
        if is_linklike(path):
            raise ManifestVerificationError(
                f"Refusing to load trust roots through symlink/junction: {path}",
                step="trust_roots",
            )
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise ManifestVerificationError(f"Could not read trust roots {path}: {exc}", step="trust_roots") from exc
        return cls.from_bytes(raw)


@runtime_checkable
class SignatureVerifier(Protocol):
    """Protocol for cryptographic signature verification providers."""

    @property
    def provider_name(self) -> str: ...

    def supported_algorithms(self) -> frozenset[str]: ...

    def verify(
        self,
        *,
        algorithm: str,
        public_key: bytes,
        message: bytes,
        signature: bytes,
    ) -> bool: ...


class FailClosedUnavailableVerifier:
    """Default fail-closed verifier used when no qualified PQ provider is configured.

    Always refuses verification instead of simulating a pass or falling back to legacy mode.
    """

    @property
    def provider_name(self) -> str:
        return "unavailable"

    def supported_algorithms(self) -> frozenset[str]:
        return frozenset()

    def verify(
        self,
        *,
        algorithm: str,
        public_key: bytes,
        message: bytes,
        signature: bytes,
    ) -> bool:
        del public_key, message, signature
        raise ManifestVerificationError(
            f"No qualified signature verification provider is configured for algorithm {algorithm!r}",
            step="verifier",
        )


UnavailableCryptoProvider = FailClosedUnavailableVerifier


def encode_spki_der(algorithm: str, public_key: bytes) -> bytes:
    """Wrap raw Ed25519 (32 B) or FIPS 204 ML-DSA-87 (2,592 B) public key bytes in SPKI DER."""
    if algorithm not in SUPPORTED_SIGNATURE_ALGORITHMS:
        raise ManifestVerificationError(f"Unsupported algorithm {algorithm!r}", step="algorithm")
    expected_len = PUBLIC_KEY_LENGTHS[algorithm]
    if len(public_key) != expected_len:
        raise ManifestVerificationError(
            f"Invalid public key length for {algorithm}: expected {expected_len}, got {len(public_key)}",
            step="trust_roots",
        )
    return _SPKI_DER_PREFIXES[algorithm] + public_key


def decode_spki_der(algorithm: str, spki_der: bytes) -> bytes:
    """Extract raw public key bytes from a canonical Ed25519 or ML-DSA-87 SPKI DER structure."""
    if algorithm not in SUPPORTED_SIGNATURE_ALGORITHMS:
        raise ManifestVerificationError(f"Unsupported algorithm {algorithm!r}", step="algorithm")
    prefix = _SPKI_DER_PREFIXES[algorithm]
    expected_total = len(prefix) + PUBLIC_KEY_LENGTHS[algorithm]
    if len(spki_der) != expected_total or not spki_der.startswith(prefix):
        raise ManifestVerificationError(
            f"Invalid SPKI DER encoding for {algorithm}: expected {expected_total} bytes with canonical prefix",
            step="trust_roots",
        )
    return spki_der[len(prefix) :]


def parse_openssl_cli_version(version_output: str) -> tuple[int, int, int] | None:
    """Parse ``OpenSSL X.Y.Z`` from ``openssl version`` stdout."""
    match = _OPENSSL_VERSION_RE.search(version_output)
    if not match:
        return None
    return (int(match.group(1)), int(match.group(2)), int(match.group(3)))


def parse_openssl_signature_algorithms(list_output: str) -> frozenset[str]:
    """Parse supported ``ed25519`` / ``ml-dsa-87`` algorithms from ``openssl list -signature-algorithms``."""
    found: set[str] = set()
    for alg, pattern in _OPENSSL_SIG_ALG_PATTERNS.items():
        if pattern.search(list_output):
            found.add(alg)
    return frozenset(found)


@dataclass(frozen=True)
class OpenSslCapabilityReport:
    """Structured offline capability probe result for an OpenSSL CLI binary."""

    binary: str | None
    version: tuple[int, int, int] | None
    supported_algorithms: frozenset[str]
    fips_validation_claimed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "binary": self.binary,
            "version": list(self.version) if self.version is not None else None,
            "supported_algorithms": sorted(self.supported_algorithms),
            "fips_validation_claimed": self.fips_validation_claimed,
        }


class OpenSslCliSignatureVerifier:
    """Optional stdlib-only verifier delegating Ed25519 / FIPS 204 ML-DSA-87 checks to OpenSSL 3.5+ CLI.

    Probes both the OpenSSL version (>= 3.5.0) and actual signature-algorithm support via
    ``openssl list -signature-algorithms``. Fails closed when ``openssl`` is missing, older
    than 3.5.0, does not advertise the requested algorithm, times out, or rejects the signature.
    Never invents bespoke cryptography and never claims FIPS certification.
    """

    def __init__(self, *, openssl_path: str | Path | None = None, timeout_seconds: int = 15) -> None:
        if isinstance(timeout_seconds, bool) or timeout_seconds < 1:
            raise ManifestVerificationError("OpenSSL verifier timeout_seconds must be >= 1", step="verifier")
        self._explicit_path = str(openssl_path) if openssl_path is not None else None
        self._timeout_seconds = timeout_seconds
        self._cached_report: OpenSslCapabilityReport | None = None

    @property
    def provider_name(self) -> str:
        if self._cached_report is not None and self._cached_report.version is not None:
            major, minor, patch = self._cached_report.version
            return f"openssl-cli-{major}.{minor}.{patch}"
        return "openssl-cli"

    def probe_capabilities(self) -> OpenSslCapabilityReport:
        """Probe OpenSSL binary version and advertised signature algorithms offline."""
        if self._cached_report is not None:
            return self._cached_report
        binary = self._explicit_path or safe_which("openssl")
        if not binary:
            self._cached_report = OpenSslCapabilityReport(
                binary=None,
                version=None,
                supported_algorithms=frozenset(),
            )
            return self._cached_report
        try:
            version_proc = subprocess.run(
                [binary, "version"],
                shell=False,
                stdin=subprocess.DEVNULL,
                check=False,
                capture_output=True,
                text=True,
                timeout=self._timeout_seconds,
            )
        except OSError, subprocess.SubprocessError:
            self._cached_report = OpenSslCapabilityReport(
                binary=binary,
                version=None,
                supported_algorithms=frozenset(),
            )
            return self._cached_report
        if version_proc.returncode != 0:
            self._cached_report = OpenSslCapabilityReport(
                binary=binary,
                version=None,
                supported_algorithms=frozenset(),
            )
            return self._cached_report
        parsed_version = parse_openssl_cli_version(version_proc.stdout or "")
        if parsed_version is None or parsed_version < (3, 5, 0):
            self._cached_report = OpenSslCapabilityReport(
                binary=binary,
                version=parsed_version,
                supported_algorithms=frozenset(),
            )
            return self._cached_report
        try:
            list_proc = subprocess.run(
                [binary, "list", "-signature-algorithms"],
                shell=False,
                stdin=subprocess.DEVNULL,
                check=False,
                capture_output=True,
                text=True,
                timeout=self._timeout_seconds,
            )
        except OSError, subprocess.SubprocessError:
            self._cached_report = OpenSslCapabilityReport(
                binary=binary,
                version=parsed_version,
                supported_algorithms=frozenset(),
            )
            return self._cached_report
        if list_proc.returncode != 0:
            self._cached_report = OpenSslCapabilityReport(
                binary=binary,
                version=parsed_version,
                supported_algorithms=frozenset(),
            )
            return self._cached_report
        supported = parse_openssl_signature_algorithms(list_proc.stdout or "")
        self._cached_report = OpenSslCapabilityReport(
            binary=binary,
            version=parsed_version,
            supported_algorithms=supported,
        )
        return self._cached_report

    def supported_algorithms(self) -> frozenset[str]:
        return self.probe_capabilities().supported_algorithms

    def verify(
        self,
        *,
        algorithm: str,
        public_key: bytes,
        message: bytes,
        signature: bytes,
    ) -> bool:
        spki_der = encode_spki_der(algorithm, public_key)
        if len(signature) != SIGNATURE_LENGTHS[algorithm]:
            raise ManifestVerificationError(
                f"Invalid signature length for {algorithm}: {len(signature)}",
                step="signature",
            )
        report = self.probe_capabilities()
        if report.binary is None or report.version is None or report.version < (3, 5, 0):
            raise ManifestVerificationError(
                f"OpenSSL 3.5+ CLI is required for {algorithm} verification but is unavailable",
                step="verifier",
            )
        if algorithm not in report.supported_algorithms:
            raise ManifestVerificationError(
                f"OpenSSL CLI ({self.provider_name}) does not advertise support for algorithm {algorithm!r}",
                step="verifier",
            )
        with tempfile.TemporaryDirectory(prefix="unpackr-verify-") as tmp:
            tmp_dir = Path(tmp)
            pub_path = tmp_dir / "pub.der"
            msg_path = tmp_dir / "msg.bin"
            sig_path = tmp_dir / "sig.bin"
            pub_path.write_bytes(spki_der)
            msg_path.write_bytes(message)
            sig_path.write_bytes(signature)
            try:
                proc = subprocess.run(
                    [
                        report.binary,
                        "pkeyutl",
                        "-verify",
                        "-pubin",
                        "-keyform",
                        "DER",
                        "-inkey",
                        str(pub_path),
                        "-rawin",
                        "-in",
                        str(msg_path),
                        "-sigfile",
                        str(sig_path),
                    ],
                    shell=False,
                    stdin=subprocess.DEVNULL,
                    check=False,
                    capture_output=True,
                    text=True,
                    timeout=self._timeout_seconds,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise ManifestVerificationError(
                    f"OpenSSL verification failed to execute: {exc}",
                    step="verifier",
                ) from exc
        return proc.returncode == 0


OpenSslCliVerifier = OpenSslCliSignatureVerifier


def default_trust_state_path() -> Path:
    """Return the default per-user trust state path outside any downloads tree."""
    if sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or (Path.home() / "AppData" / "Local"))
        return base / "unpackr" / "update_trust_state.json"
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "unpackr" / "update_trust_state.json"
    base = Path(os.environ.get("XDG_STATE_HOME") or (Path.home() / ".local" / "state"))
    return base / "unpackr" / "update_trust_state.json"


def ensure_path_outside_directory(target_path: Path, forbidden_root: Path) -> None:
    """Raise ``ManifestVerificationError`` if ``target_path`` resides inside ``forbidden_root``."""
    resolved_target = target_path.resolve(strict=False)
    resolved_root = forbidden_root.resolve(strict=False)
    if resolved_target == resolved_root or resolved_target.is_relative_to(resolved_root):
        raise ManifestVerificationError(
            f"Trust state path {target_path} must be stored outside downloads tree {forbidden_root}",
            step="trust_state",
        )


@dataclass(frozen=True)
class UpdateTrustState:
    """Persisted local enrollment and anti-rollback state for wheel updates."""

    policy_mode: UpdatePolicyMode = UpdatePolicyMode.LEGACY_CHECKSUM
    highest_accepted_version: str | None = None
    highest_manifest_epoch: int = 0
    pinned_version: str | None = None
    pinned_sha512: str | None = None
    enrolled_at: str | None = None
    updated_at: str | None = None
    schema: str = TRUST_STATE_SCHEMA_VERSION

    def __post_init__(self) -> None:
        if self.schema != TRUST_STATE_SCHEMA_VERSION:
            raise ManifestVerificationError(
                f"Unsupported trust state schema {self.schema!r}",
                step="trust_state",
            )
        if self.highest_accepted_version is not None and not _SEMVER_EXACT_RE.match(self.highest_accepted_version):
            raise ManifestVerificationError(
                f"Invalid highest_accepted_version {self.highest_accepted_version!r}",
                step="trust_state",
            )
        _require_int(
            self.highest_manifest_epoch,
            field_name="highest_manifest_epoch",
            minimum=0,
            step="trust_state",
        )
        if (self.pinned_version is None) != (self.pinned_sha512 is None):
            raise ManifestVerificationError(
                "pinned_version and pinned_sha512 must either both be set or both be null",
                step="trust_state",
            )
        if self.pinned_version is not None and not _SEMVER_EXACT_RE.match(self.pinned_version):
            raise ManifestVerificationError(
                f"Invalid pinned_version {self.pinned_version!r}",
                step="trust_state",
            )
        if self.pinned_sha512 is not None:
            _require_lower_hex(
                self.pinned_sha512,
                expected_bytes=64,
                field_name="pinned_sha512",
                step="trust_state",
            )
        if self.enrolled_at is not None:
            parse_rfc3339_utc(self.enrolled_at, field_name="enrolled_at", step="trust_state")
        if self.updated_at is not None:
            parse_rfc3339_utc(self.updated_at, field_name="updated_at", step="trust_state")

    @property
    def is_enrolled(self) -> bool:
        return self.policy_mode != UpdatePolicyMode.LEGACY_CHECKSUM

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema": self.schema,
            "policy_mode": self.policy_mode.value,
            "highest_accepted_version": self.highest_accepted_version,
            "highest_manifest_epoch": self.highest_manifest_epoch,
            "pinned_version": self.pinned_version,
            "pinned_sha512": self.pinned_sha512,
            "enrolled_at": self.enrolled_at,
            "updated_at": self.updated_at,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> UpdateTrustState:
        _check_exact_keys(data, _TRUST_STATE_FIELDS, label="update trust state", step="trust_state")
        raw_mode = _require_non_empty_str(data["policy_mode"], field_name="policy_mode", step="trust_state")
        try:
            mode = UpdatePolicyMode(raw_mode)
        except ValueError as exc:
            raise ManifestVerificationError(
                f"Unknown persisted policy_mode {raw_mode!r}",
                step="trust_state",
            ) from exc

        def _opt_str(key: str) -> str | None:
            val = data[key]
            if val is None:
                return None
            return _require_non_empty_str(val, field_name=key, step="trust_state")

        return cls(
            schema=_require_non_empty_str(data["schema"], field_name="schema", step="trust_state"),
            policy_mode=mode,
            highest_accepted_version=_opt_str("highest_accepted_version"),
            highest_manifest_epoch=_require_int(
                data["highest_manifest_epoch"],
                field_name="highest_manifest_epoch",
                minimum=0,
                step="trust_state",
            ),
            pinned_version=_opt_str("pinned_version"),
            pinned_sha512=_opt_str("pinned_sha512"),
            enrolled_at=_opt_str("enrolled_at"),
            updated_at=_opt_str("updated_at"),
        )

    @classmethod
    def load(cls, path: Path, *, require_existing: bool = False) -> UpdateTrustState:
        """Load persisted trust state. Fail closed on corrupt or symlinked state files."""
        if is_linklike(path):
            raise ManifestVerificationError(
                f"Refusing to read trust state through symlink/junction: {path}",
                step="trust_state",
            )
        if not path.exists():
            if require_existing:
                raise ManifestVerificationError(
                    f"Persisted trust state missing at {path}; authenticated rebootstrap required",
                    step="trust_state",
                )
            return cls()
        try:
            raw = path.read_bytes()
        except OSError as exc:
            raise ManifestVerificationError(
                f"Could not read trust state {path}: {exc}",
                step="trust_state",
            ) from exc
        data = _parse_strict_json_object(
            raw,
            max_bytes=MAX_TRUST_STATE_BYTES,
            label="update trust state",
            step="trust_state",
        )
        return cls.from_dict(data)

    def save_atomic(self, path: Path) -> None:
        """Atomically persist trust state using temp file + fsync + ``os.replace``."""
        with _state_lock_for(path):
            if is_linklike(path):
                raise ManifestVerificationError(
                    f"Refusing to write trust state through symlink/junction: {path}",
                    step="trust_state",
                )
            path.parent.mkdir(parents=True, exist_ok=True)
            payload = (json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n").encode("utf-8")
            tmp_path: Path | None = None
            try:
                with tempfile.NamedTemporaryFile(
                    mode="wb",
                    dir=path.parent,
                    prefix=f".{path.name}.",
                    suffix=".tmp",
                    delete=False,
                ) as handle:
                    created_tmp = Path(handle.name)
                    tmp_path = created_tmp
                    handle.write(payload)
                    handle.flush()
                    os.fsync(handle.fileno())
                if is_linklike(created_tmp):
                    raise OSError(f"Refusing to replace via symlink/junction temp file: {created_tmp}")
                last_error: OSError | None = None
                for attempt in range(5):
                    try:
                        os.replace(created_tmp, path)
                        tmp_path = None
                        fsync_dir(path.parent)
                        return
                    except OSError as exc:
                        last_error = exc
                        time.sleep(0.02 * (attempt + 1))
                if last_error is not None:
                    raise last_error
            except OSError as exc:
                raise ManifestVerificationError(
                    f"Failed to durably persist trust state {path}: {exc}",
                    step="trust_state",
                ) from exc
            finally:
                if tmp_path is not None:
                    with contextlib.suppress(OSError):
                        tmp_path.unlink(missing_ok=True)

    def validate_candidate(
        self,
        *,
        current_version: str,
        candidate_version: str,
        manifest_epoch: int | None,
        artifact_sha512: str | None,
        requested_mode: UpdatePolicyMode | None = None,
    ) -> None:
        """Enforce anti-downgrade, anti-rollback, and identical-retry digest pinning."""
        if requested_mode is not None and is_policy_downgrade(self.policy_mode, requested_mode):
            raise ManifestVerificationError(
                f"Refusing policy downgrade from {self.policy_mode.value!r} to {requested_mode.value!r}",
                step="policy",
            )
        current_v = parse_version(current_version)
        candidate_v = parse_version(candidate_version)
        if current_v is None or candidate_v is None:
            raise ManifestVerificationError(
                f"Invalid version comparison: current={current_version!r}, candidate={candidate_version!r}",
                step="version",
            )
        if candidate_v <= current_v:
            raise ManifestVerificationError(
                f"Candidate version {candidate_version!r} is not newer than installed {current_version!r}",
                step="version",
            )

        if manifest_epoch is not None and manifest_epoch < self.highest_manifest_epoch:
            raise ManifestVerificationError(
                f"Refusing manifest epoch rollback: {manifest_epoch} < {self.highest_manifest_epoch}",
                step="rollback",
            )

        if self.highest_accepted_version is not None:
            highest_v = parse_version(self.highest_accepted_version)
            if highest_v is None:
                raise ManifestVerificationError(
                    f"Corrupt persisted highest_accepted_version {self.highest_accepted_version!r}",
                    step="trust_state",
                )
            if candidate_v < highest_v:
                raise ManifestVerificationError(
                    f"Refusing version rollback: {candidate_version!r} < highest accepted {self.highest_accepted_version!r}",
                    step="rollback",
                )
            if candidate_v == highest_v:
                if (
                    self.pinned_version != candidate_version
                    or self.pinned_sha512 is None
                    or artifact_sha512 is None
                    or not hmac.compare_digest(self.pinned_sha512, artifact_sha512)
                ):
                    raise ManifestVerificationError(
                        f"Refusing same-version update {candidate_version!r} with changed artifact bytes (pin mismatch)",
                        step="pin",
                    )
            elif (
                manifest_epoch is not None
                and self.highest_manifest_epoch > 0
                and manifest_epoch <= self.highest_manifest_epoch
            ):
                raise ManifestVerificationError(
                    f"Refusing non-advancing manifest epoch {manifest_epoch} for newer release {candidate_version!r} "
                    f"(highest seen: {self.highest_manifest_epoch})",
                    step="rollback",
                )

    def with_accepted_update(
        self,
        *,
        policy_mode: UpdatePolicyMode,
        version: str,
        manifest_epoch: int,
        artifact_sha512: str,
        now: datetime,
    ) -> UpdateTrustState:
        """Return a new ``UpdateTrustState`` advancing accepted version, epoch, and pin."""
        if is_policy_downgrade(self.policy_mode, policy_mode):
            raise ManifestVerificationError(
                f"Refusing policy downgrade from {self.policy_mode.value!r} to {policy_mode.value!r}",
                step="policy",
            )
        timestamp = format_rfc3339_utc(now)
        enrolled_at = self.enrolled_at or (timestamp if policy_mode != UpdatePolicyMode.LEGACY_CHECKSUM else None)
        return UpdateTrustState(
            policy_mode=policy_mode,
            highest_accepted_version=version,
            highest_manifest_epoch=max(self.highest_manifest_epoch, manifest_epoch),
            pinned_version=version,
            pinned_sha512=artifact_sha512,
            enrolled_at=enrolled_at,
            updated_at=timestamp,
        )


def enroll_trust_policy(
    state_path: Path,
    target_mode: UpdatePolicyMode,
    *,
    now: datetime | None = None,
    downloads_dir: Path | None = None,
) -> UpdateTrustState:
    """Explicitly enroll or strengthen local update trust policy and persist atomically."""
    if downloads_dir is not None:
        ensure_path_outside_directory(state_path, downloads_dir)
    with _state_lock_for(state_path):
        current = UpdateTrustState.load(state_path)
        if is_policy_downgrade(current.policy_mode, target_mode):
            raise ManifestVerificationError(
                f"Refusing policy downgrade from {current.policy_mode.value!r} to {target_mode.value!r}",
                step="policy",
            )
        ts = format_rfc3339_utc(now or datetime.now(UTC))
        enrolled_at = current.enrolled_at or (ts if target_mode != UpdatePolicyMode.LEGACY_CHECKSUM else None)
        updated = UpdateTrustState(
            policy_mode=target_mode,
            highest_accepted_version=current.highest_accepted_version,
            highest_manifest_epoch=current.highest_manifest_epoch,
            pinned_version=current.pinned_version,
            pinned_sha512=current.pinned_sha512,
            enrolled_at=enrolled_at,
            updated_at=ts,
        )
        updated.save_atomic(state_path)
        return updated


@dataclass(frozen=True)
class ManifestVerificationReceipt:
    """Structured receipt from an offline legacy or authenticated update verification."""

    policy_mode: UpdatePolicyMode
    policy_id: str | None
    version: str
    wheel_filename: str
    wheel_size: int
    digests: ArtifactDigests
    manifest_epoch: int | None
    verified_key_ids: tuple[str, ...]
    verified_algorithms: tuple[str, ...]
    verifier_provider: str
    independent_publisher_authenticated: bool
    verified_at: str
    fips_validation_claimed: bool = False
    pq_transport_claimed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "policy_mode": self.policy_mode.value,
            "policy_id": self.policy_id,
            "version": self.version,
            "wheel_filename": self.wheel_filename,
            "wheel_size": self.wheel_size,
            "digests": self.digests.to_dict(),
            "manifest_epoch": self.manifest_epoch,
            "verified_key_ids": list(self.verified_key_ids),
            "verified_algorithms": list(self.verified_algorithms),
            "verifier_provider": self.verifier_provider,
            "independent_publisher_authenticated": self.independent_publisher_authenticated,
            "verified_at": self.verified_at,
            "fips_validation_claimed": self.fips_validation_claimed,
            "pq_transport_claimed": self.pq_transport_claimed,
        }


def _required_algorithms_for_mode(policy_mode: UpdatePolicyMode) -> tuple[str, ...]:
    if policy_mode == UpdatePolicyMode.HYBRID_DUAL_ANCHOR:
        return ("ed25519", "ml-dsa-87")
    if policy_mode == UpdatePolicyMode.PQ_STRICT:
        return ("ml-dsa-87",)
    raise ManifestVerificationError(
        f"Policy mode {policy_mode.value!r} is not an authenticated manifest policy",
        step="policy",
    )


def verify_release_manifest(
    *,
    manifest_bytes: bytes,
    wheel_path: Path,
    trust_roots: TrustRootStore,
    policy_mode: UpdatePolicyMode,
    verifier: SignatureVerifier | None = None,
    expected_version: str | None = None,
    expected_wheel_filename: str | None = None,
    now: datetime | None = None,
) -> ManifestVerificationReceipt:
    """Verify a signed release manifest, its threshold signatures, digests, and wheel archive."""
    required_algs = _required_algorithms_for_mode(policy_mode)
    now_utc = (now or datetime.now(UTC)).astimezone(UTC)

    manifest = ReleaseManifest.from_bytes(manifest_bytes)

    if manifest.policy_id not in trust_roots.allowed_policy_ids:
        raise ManifestVerificationError(
            f"Manifest policy_id {manifest.policy_id!r} is not authorized by local trust roots",
            step="policy",
        )

    if expected_version is not None and manifest.version != expected_version:
        raise ManifestVerificationError(
            f"Manifest version {manifest.version!r} does not match expected {expected_version!r}",
            step="binding",
        )

    if expected_wheel_filename is not None and manifest.wheel_filename != expected_wheel_filename:
        raise ManifestVerificationError(
            f"Manifest wheel_filename {manifest.wheel_filename!r} does not match expected {expected_wheel_filename!r}",
            step="binding",
        )

    issued_dt = parse_rfc3339_utc(manifest.issued_at, field_name="issued_at", step="timestamp")
    expires_dt = parse_rfc3339_utc(manifest.expires_at, field_name="expires_at", step="timestamp")
    if now_utc < issued_dt:
        raise ManifestVerificationError(
            f"Manifest is not yet valid (issued_at={manifest.issued_at}, now={format_rfc3339_utc(now_utc)})",
            step="timestamp",
        )
    if now_utc >= expires_dt:
        raise ManifestVerificationError(
            f"Manifest has expired (expires_at={manifest.expires_at}, now={format_rfc3339_utc(now_utc)})",
            step="timestamp",
        )

    if not manifest.signatures:
        raise ManifestVerificationError("Manifest contains no signatures", step="signature")

    active_verifier: SignatureVerifier = verifier if verifier is not None else FailClosedUnavailableVerifier()
    supported = active_verifier.supported_algorithms()
    missing_algs = [alg for alg in required_algs if alg not in supported]
    if missing_algs:
        raise ManifestVerificationError(
            f"Signature verifier {active_verifier.provider_name!r} does not support required algorithm(s): "
            f"{', '.join(missing_algs)}",
            step="verifier",
        )

    payload_bytes = canonical_manifest_payload(manifest)
    verified_by_alg: dict[str, list[str]] = {alg: [] for alg in SUPPORTED_SIGNATURE_ALGORITHMS}
    untrusted_keys: list[str] = []
    inactive_keys: list[str] = []

    for sig in manifest.signatures:
        if trust_roots.is_revoked(sig.key_id):
            raise ManifestVerificationError(
                f"Manifest signature references revoked key {sig.key_id!r}",
                step="revocation",
            )
        root_key = trust_roots.get_key(sig.key_id)
        if root_key is None:
            untrusted_keys.append(sig.key_id)
            continue
        if trust_roots.is_public_key_revoked(root_key.public_key_bytes):
            raise ManifestVerificationError(
                f"Manifest signature uses revoked public key material via key_id {sig.key_id!r}",
                step="revocation",
            )
        if root_key.algorithm != sig.algorithm:
            raise ManifestVerificationError(
                f"Signature algorithm {sig.algorithm!r} does not match root key {root_key.key_id!r} "
                f"algorithm {root_key.algorithm!r}",
                step="algorithm",
            )
        if not root_key.is_active_at(now_utc):
            inactive_keys.append(root_key.key_id)
            continue
        is_valid = active_verifier.verify(
            algorithm=root_key.algorithm,
            public_key=root_key.public_key_bytes,
            message=payload_bytes,
            signature=sig.signature_bytes,
        )
        if not is_valid:
            raise ManifestVerificationError(
                f"Cryptographic signature verification failed for key {root_key.key_id!r} ({root_key.algorithm})",
                step="signature",
            )
        verified_by_alg[root_key.algorithm].append(root_key.key_id)

    for alg in required_algs:
        count = len(verified_by_alg[alg])
        if count < trust_roots.threshold:
            reasons: list[str] = [
                f"required {trust_roots.threshold} valid {alg} signature(s) for policy {policy_mode.value!r}, got {count}"
            ]
            if alg == "ml-dsa-87" and count == 0 and any(verified_by_alg["ed25519"]):
                reasons.append("possible stripped post-quantum signature downgrade")
            if untrusted_keys:
                reasons.append(f"untrusted key_id(s): {', '.join(untrusted_keys)}")
            if inactive_keys:
                reasons.append(f"expired/inactive key_id(s): {', '.join(inactive_keys)}")
            raise ManifestVerificationError("; ".join(reasons), step="signature")

    if policy_mode == UpdatePolicyMode.HYBRID_DUAL_ANCHOR:
        overlap_ids = set(verified_by_alg["ed25519"]) & set(verified_by_alg["ml-dsa-87"])
        if overlap_ids:
            raise ManifestVerificationError(
                f"RFC 10073 section 9.3 key separation violation: non-disjoint Ed25519 and ML-DSA-87 "
                f"verified key_id(s): {', '.join(sorted(overlap_ids))}",
                step="signature",
            )

    try:
        actual_size = wheel_path.stat().st_size
    except OSError as exc:
        raise ManifestVerificationError(f"Could not stat staged wheel {wheel_path}: {exc}", step="digest") from exc
    if actual_size != manifest.wheel_size:
        raise ManifestVerificationError(
            f"Wheel size mismatch for {manifest.wheel_filename}: expected {manifest.wheel_size}, got {actual_size}",
            step="digest",
        )

    actual_digests = compute_file_digests(wheel_path)
    for digest_name, expected_val, actual_val in (
        ("sha256", manifest.digests.sha256, actual_digests.sha256),
        ("sha384", manifest.digests.sha384, actual_digests.sha384),
        ("sha512", manifest.digests.sha512, actual_digests.sha512),
    ):
        if not hmac.compare_digest(actual_val, expected_val):
            raise ManifestVerificationError(
                f"{digest_name.upper()} digest mismatch for {manifest.wheel_filename}",
                step="digest",
            )

    try:
        verify_wheel_archive(wheel_path, manifest.version)
    except UpdateError as exc:
        raise ManifestVerificationError(str(exc), step="wheel_archive") from exc

    verified_keys: list[str] = []
    verified_algs: list[str] = []
    for alg in required_algs:
        verified_keys.extend(verified_by_alg[alg])
        verified_algs.append(alg)

    return ManifestVerificationReceipt(
        policy_mode=policy_mode,
        policy_id=manifest.policy_id,
        version=manifest.version,
        wheel_filename=manifest.wheel_filename,
        wheel_size=actual_size,
        digests=actual_digests,
        manifest_epoch=manifest.manifest_epoch,
        verified_key_ids=tuple(verified_keys),
        verified_algorithms=tuple(verified_algs),
        verifier_provider=active_verifier.provider_name,
        independent_publisher_authenticated=True,
        verified_at=format_rfc3339_utc(now_utc),
        fips_validation_claimed=False,
        pq_transport_claimed=False,
    )


def verify_and_stage_authenticated_update(
    *,
    current_version: str,
    release_version: str,
    wheel_filename: str,
    wheel_bytes: bytes,
    state_path: Path,
    installer: Callable[[Path], int],
    manifest_bytes: bytes | None = None,
    expected_sha256: str | None = None,
    trust_roots: TrustRootStore | None = None,
    verifier: SignatureVerifier | None = None,
    requested_policy_mode: UpdatePolicyMode | None = None,
    downloads_dir: Path | None = None,
    staging_parent: Path | None = None,
    now: datetime | None = None,
    state_writer: Callable[[UpdateTrustState, Path], None] | None = None,
) -> ManifestVerificationReceipt:
    """Atomically verify, stage, commit trust state, and invoke installer for a release wheel.

    On any verification, rollback, pin, or state persistence failure:
    - All staged temporary files are removed.
    - The installer is never invoked.
    - Any prior accepted ``UpdateTrustState`` on disk is preserved unchanged.
    """
    if downloads_dir is not None:
        ensure_path_outside_directory(state_path, downloads_dir)
    now_utc = (now or datetime.now(UTC)).astimezone(UTC)

    with _state_lock_for(state_path):
        prior_state = UpdateTrustState.load(state_path)
        effective_mode = prior_state.policy_mode
        if requested_policy_mode is not None:
            if is_policy_downgrade(prior_state.policy_mode, requested_policy_mode):
                raise ManifestVerificationError(
                    f"Refusing policy downgrade from {prior_state.policy_mode.value!r} "
                    f"to {requested_policy_mode.value!r}",
                    step="policy",
                )
            effective_mode = requested_policy_mode

        _validate_wheel_filename(wheel_filename, release_version)
        if not wheel_bytes or len(wheel_bytes) > MAX_WHEEL_BYTES:
            raise ManifestVerificationError(
                f"Wheel payload size {len(wheel_bytes)} is outside allowed bounds (1..{MAX_WHEEL_BYTES})",
                step="staging",
            )

        current_v = parse_version(current_version)
        release_v = parse_version(release_version)
        if current_v is None or release_v is None or release_v <= current_v:
            raise ManifestVerificationError(
                f"Release version {release_version!r} is not newer than installed {current_version!r}",
                step="version",
            )

        with tempfile.TemporaryDirectory(prefix="unpackr-auth-stage-", dir=staging_parent) as tmp:
            staged_wheel = Path(tmp) / wheel_filename
            staged_wheel.write_bytes(wheel_bytes)

            if effective_mode == UpdatePolicyMode.LEGACY_CHECKSUM:
                if not expected_sha256 or not verify_sha256(staged_wheel, expected_sha256):
                    raise ManifestVerificationError(
                        f"Legacy SHA-256 verification failed for {wheel_filename}",
                        step="digest",
                    )
                try:
                    verify_wheel_archive(staged_wheel, release_version)
                except UpdateError as exc:
                    raise ManifestVerificationError(str(exc), step="wheel_archive") from exc
                digests = compute_file_digests(staged_wheel)
                receipt = ManifestVerificationReceipt(
                    policy_mode=UpdatePolicyMode.LEGACY_CHECKSUM,
                    policy_id=None,
                    version=release_version,
                    wheel_filename=wheel_filename,
                    wheel_size=len(wheel_bytes),
                    digests=digests,
                    manifest_epoch=None,
                    verified_key_ids=(),
                    verified_algorithms=(),
                    verifier_provider="legacy_sha256",
                    independent_publisher_authenticated=False,
                    verified_at=format_rfc3339_utc(now_utc),
                    fips_validation_claimed=False,
                    pq_transport_claimed=False,
                )
                rc = installer(staged_wheel)
                if rc != 0:
                    raise ManifestVerificationError(
                        f"Installer exited with code {rc}",
                        step="installer",
                    )
                return receipt

            if manifest_bytes is None:
                raise ManifestVerificationError(
                    f"Missing signed release manifest under enrolled policy {effective_mode.value!r}; "
                    "refusing fallback to legacy mode",
                    step="manifest",
                )
            if trust_roots is None:
                raise ManifestVerificationError(
                    f"Missing trust root store under enrolled policy {effective_mode.value!r}",
                    step="trust_roots",
                )

            receipt = verify_release_manifest(
                manifest_bytes=manifest_bytes,
                wheel_path=staged_wheel,
                trust_roots=trust_roots,
                policy_mode=effective_mode,
                verifier=verifier,
                expected_version=release_version,
                expected_wheel_filename=wheel_filename,
                now=now_utc,
            )
            if receipt.manifest_epoch is None:
                raise ManifestVerificationError("Verified manifest missing manifest_epoch", step="manifest")

            prior_state.validate_candidate(
                current_version=current_version,
                candidate_version=receipt.version,
                manifest_epoch=receipt.manifest_epoch,
                artifact_sha512=receipt.digests.sha512,
                requested_mode=effective_mode,
            )

            next_state = prior_state.with_accepted_update(
                policy_mode=effective_mode,
                version=receipt.version,
                manifest_epoch=receipt.manifest_epoch,
                artifact_sha512=receipt.digests.sha512,
                now=now_utc,
            )
            try:
                if state_writer is not None:
                    state_writer(next_state, state_path)
                else:
                    next_state.save_atomic(state_path)
            except ManifestVerificationError:
                raise
            except OSError as exc:
                raise ManifestVerificationError(
                    f"Interrupted trust state write at {state_path}: {exc}",
                    step="trust_state",
                ) from exc

            rc = installer(staged_wheel)
            if rc != 0:
                raise ManifestVerificationError(
                    f"Installer exited with code {rc}; accepted state remains pinned to {receipt.version}",
                    step="installer",
                )
            return receipt
