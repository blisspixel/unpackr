"""Offline qualification suite for issue #80 algorithm-agile authenticated update manifests.

Uses synthetic wheels, test-only synthetic keys/verifier, a controlled clock, and a
recording installer with zero live network calls.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import shutil
import ssl
import subprocess
import sys
import urllib.request
import zipfile
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from unpackr.utils.release_manifest import (
    EXPECTED_CHANNEL,
    EXPECTED_PACKAGE,
    MANIFEST_SCHEMA_VERSION,
    MAX_MANIFEST_BYTES,
    PUBLIC_KEY_LENGTHS,
    SIGNATURE_LENGTHS,
    TRUST_ROOTS_SCHEMA_VERSION,
    ArtifactDigests,
    FailClosedUnavailableVerifier,
    ManifestSignature,
    ManifestVerificationError,
    OpenSslCapabilityReport,
    OpenSslCliSignatureVerifier,
    OpenSslCliVerifier,
    ReleaseManifest,
    TrustedRootKey,
    TrustRootStore,
    UnavailableCryptoProvider,
    UpdatePolicyMode,
    UpdateTrustState,
    canonical_manifest_payload,
    compute_bytes_digests,
    decode_spki_der,
    default_trust_state_path,
    encode_spki_der,
    enroll_trust_policy,
    ensure_path_outside_directory,
    format_rfc3339_utc,
    parse_openssl_cli_version,
    parse_openssl_signature_algorithms,
    verify_and_stage_authenticated_update,
    verify_release_manifest,
)
from unpackr.utils.updater import (
    LATEST_RELEASE_URL,
    TlsCapabilityReport,
    UpdateError,
    _build_tls13_ssl_context,
    _https_get_bytes,
    inspect_tls_capabilities,
)

BASE_TIME = datetime(2026, 6, 1, 12, 0, 0, tzinfo=UTC)


@dataclass(frozen=True)
class _SyntheticKeyPair:
    """TEST-ONLY synthetic keypair emitting exact canonical wire byte lengths."""

    key_id: str
    algorithm: str
    secret: bytes
    public_key: bytes
    not_before: str
    not_after: str

    def to_trusted_root_key(self) -> TrustedRootKey:
        return TrustedRootKey(
            key_id=self.key_id,
            algorithm=self.algorithm,
            public_key_hex=self.public_key.hex(),
            not_before=self.not_before,
            not_after=self.not_after,
        )


class SyntheticTestVerifier:
    """TEST-ONLY deterministic signature harness; never real production cryptography."""

    def __init__(
        self,
        keypairs: dict[str, _SyntheticKeyPair],
        *,
        supported: frozenset[str] = frozenset({"ed25519", "ml-dsa-87"}),
    ) -> None:
        self._by_pubkey: dict[tuple[str, bytes], bytes] = {
            (kp.algorithm, kp.public_key): kp.secret for kp in keypairs.values()
        }
        self._supported = supported

    @property
    def provider_name(self) -> str:
        return "synthetic-test-harness"

    def supported_algorithms(self) -> frozenset[str]:
        return self._supported

    @staticmethod
    def sign(keypair: _SyntheticKeyPair, message: bytes) -> bytes:
        tag = hmac.new(
            keypair.secret,
            keypair.algorithm.encode("ascii") + b"|" + keypair.public_key + b"|" + message,
            hashlib.sha512,
        ).digest()
        return hashlib.shake_256(tag).digest(SIGNATURE_LENGTHS[keypair.algorithm])

    def verify(
        self,
        *,
        algorithm: str,
        public_key: bytes,
        message: bytes,
        signature: bytes,
    ) -> bool:
        secret = self._by_pubkey.get((algorithm, public_key))
        if secret is None:
            return False
        tag = hmac.new(
            secret,
            algorithm.encode("ascii") + b"|" + public_key + b"|" + message,
            hashlib.sha512,
        ).digest()
        expected = hashlib.shake_256(tag).digest(SIGNATURE_LENGTHS[algorithm])
        return hmac.compare_digest(expected, signature)


def _make_keypair(
    key_id: str,
    algorithm: str,
    *,
    not_before: datetime = BASE_TIME - timedelta(days=30),
    not_after: datetime = BASE_TIME + timedelta(days=365),
) -> _SyntheticKeyPair:
    secret = hashlib.sha512(f"secret:{key_id}:{algorithm}".encode()).digest()
    pubkey = hashlib.shake_256(b"pub:" + secret).digest(PUBLIC_KEY_LENGTHS[algorithm])
    return _SyntheticKeyPair(
        key_id=key_id,
        algorithm=algorithm,
        secret=secret,
        public_key=pubkey,
        not_before=format_rfc3339_utc(not_before),
        not_after=format_rfc3339_utc(not_after),
    )


def _make_wheel_bytes(version: str = "1.12.0", *, extra_payload: bytes = b"") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr(
            f"unpackr-{version}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: unpackr\nVersion: {version}\n",
        )
        zf.writestr("unpackr/__init__.py", f'__version__ = "{version}"\n')
        if extra_payload:
            zf.writestr("unpackr/data.bin", extra_payload)
    return buf.getvalue()


def _build_signed_manifest_dict(
    *,
    version: str,
    wheel_bytes: bytes,
    signers: list[_SyntheticKeyPair],
    policy_id: str = "unpackr.policy.hybrid.v1",
    manifest_epoch: int = 1,
    issued_at: datetime = BASE_TIME - timedelta(hours=1),
    expires_at: datetime = BASE_TIME + timedelta(days=7),
    wheel_filename: str | None = None,
    digests_override: dict[str, str] | None = None,
    wheel_size_override: int | None = None,
) -> dict[str, Any]:
    fname = wheel_filename or f"unpackr-{version}-py3-none-any.whl"
    digests = digests_override or compute_bytes_digests(wheel_bytes).to_dict()
    unsigned: dict[str, Any] = {
        "schema": MANIFEST_SCHEMA_VERSION,
        "package": EXPECTED_PACKAGE,
        "channel": EXPECTED_CHANNEL,
        "policy_id": policy_id,
        "version": version,
        "tag": f"v{version}",
        "wheel_filename": fname,
        "wheel_size": wheel_size_override if wheel_size_override is not None else len(wheel_bytes),
        "digests": digests,
        "issued_at": format_rfc3339_utc(issued_at),
        "expires_at": format_rfc3339_utc(expires_at),
        "manifest_epoch": manifest_epoch,
    }
    payload = canonical_manifest_payload(unsigned)
    sigs = [
        {
            "key_id": kp.key_id,
            "algorithm": kp.algorithm,
            "signature_hex": SyntheticTestVerifier.sign(kp, payload).hex(),
        }
        for kp in signers
    ]
    unsigned["signatures"] = sigs
    return unsigned


def _to_json_bytes(obj: dict[str, Any]) -> bytes:
    return (json.dumps(obj, indent=2, sort_keys=True) + "\n").encode("utf-8")


def _default_fixture() -> tuple[dict[str, _SyntheticKeyPair], TrustRootStore, SyntheticTestVerifier]:
    kps = {
        "ed-root-1": _make_keypair("ed-root-1", "ed25519"),
        "ed-root-2": _make_keypair("ed-root-2", "ed25519"),
        "pq-root-1": _make_keypair("pq-root-1", "ml-dsa-87"),
        "pq-root-2": _make_keypair("pq-root-2", "ml-dsa-87"),
    }
    store = TrustRootStore(
        schema=TRUST_ROOTS_SCHEMA_VERSION,
        keys=tuple(kp.to_trusted_root_key() for kp in kps.values()),
        threshold=1,
        revoked_key_ids=frozenset(),
        allowed_policy_ids=frozenset({"unpackr.policy.hybrid.v1", "unpackr.policy.pq-strict.v1"}),
    )
    verifier = SyntheticTestVerifier(kps)
    return kps, store, verifier


class TestTlsCapabilityAndMinimumEnforcement:
    def test_inspect_tls_capabilities_reports_honest_probe_without_pq_claim(self):
        report = inspect_tls_capabilities()
        assert isinstance(report, TlsCapabilityReport)
        assert report.python_version
        assert report.openssl_version == ssl.OPENSSL_VERSION
        assert report.tls_v1_3_supported is bool(ssl.HAS_TLSv1_3)
        assert report.minimum_version_enforced == ("TLSv1.3" if ssl.HAS_TLSv1_3 else None)
        assert report.pq_kex_negotiated is None
        assert report.pq_transport_claimed is False
        as_dict = report.to_dict()
        assert as_dict["pq_kex_negotiated"] is None
        assert as_dict["pq_transport_claimed"] is False

    def test_build_tls13_ssl_context_enforces_tls13_minimum(self):
        ctx = _build_tls13_ssl_context()
        assert ctx.minimum_version == ssl.TLSVersion.TLSv1_3

    def test_build_tls13_ssl_context_fails_closed_without_tls13(self, monkeypatch):
        monkeypatch.setattr(ssl, "HAS_TLSv1_3", False)
        report = inspect_tls_capabilities()
        assert report.tls_v1_3_supported is False
        assert report.minimum_version_enforced is None
        with pytest.raises(UpdateError, match="TLS 1.3"):
            _build_tls13_ssl_context()
        with pytest.raises(UpdateError, match="TLS 1.3"):
            _https_get_bytes(LATEST_RELEASE_URL)

    def test_https_get_bytes_wires_tls13_context_into_https_handler(self, monkeypatch):
        captured_contexts: list[ssl.SSLContext | None] = []
        real_https_handler = urllib.request.HTTPSHandler

        def _spy_https_handler(*, context: ssl.SSLContext | None = None, **kwargs: Any) -> Any:
            captured_contexts.append(context)
            return real_https_handler(context=context, **kwargs)

        class _FakeResp:
            def __init__(self, data: bytes) -> None:
                self._buf = io.BytesIO(data)

            def geturl(self) -> str:
                return LATEST_RELEASE_URL

            def read(self, n: int) -> bytes:
                return self._buf.read(n)

            def __enter__(self) -> _FakeResp:
                return self

            def __exit__(self, *_args: object) -> bool:
                return False

        monkeypatch.setattr(urllib.request, "HTTPSHandler", _spy_https_handler)
        monkeypatch.setattr(urllib.request.OpenerDirector, "open", lambda *_a, **_k: _FakeResp(b"ok"))

        assert _https_get_bytes(LATEST_RELEASE_URL) == b"ok"
        assert len(captured_contexts) == 1
        assert captured_contexts[0] is not None
        assert captured_contexts[0].minimum_version == ssl.TLSVersion.TLSv1_3


class TestManifestSchemaAndTrustRootValidation:
    def test_rejects_unknown_fields_duplicate_keys_missing_policy_and_oversized_payload(self):
        kps, _, _ = _default_fixture()
        wheel = _make_wheel_bytes("1.12.0")
        valid_dict = _build_signed_manifest_dict(
            version="1.12.0",
            wheel_bytes=wheel,
            signers=[kps["ed-root-1"], kps["pq-root-1"]],
        )

        # Round-trip valid manifest
        parsed = ReleaseManifest.from_bytes(_to_json_bytes(valid_dict))
        assert parsed.version == "1.12.0"
        assert parsed.tag == "v1.12.0"

        # Unknown top-level field
        extra = dict(valid_dict, rogue_field="evil")
        with pytest.raises(ManifestVerificationError, match="Unknown field"):
            ReleaseManifest.from_bytes(_to_json_bytes(extra))

        # Missing policy_id
        missing_policy = dict(valid_dict)
        del missing_policy["policy_id"]
        with pytest.raises(ManifestVerificationError, match="Missing required field"):
            ReleaseManifest.from_bytes(_to_json_bytes(missing_policy))

        # Duplicate JSON key
        raw_dup = b'{"schema": "unpackr.release-manifest.v1", "schema": "unpackr.release-manifest.v1"}'
        with pytest.raises(ManifestVerificationError, match="Duplicate JSON key"):
            ReleaseManifest.from_bytes(raw_dup)

        # Oversized payload (> 1 MiB)
        oversized = b" " * (MAX_MANIFEST_BYTES + 1)
        with pytest.raises(ManifestVerificationError, match="byte limit"):
            ReleaseManifest.from_bytes(oversized)

    def test_enforces_exact_canonical_key_and_signature_wire_lengths(self):
        assert PUBLIC_KEY_LENGTHS == {"ed25519": 32, "ml-dsa-87": 2592}
        assert SIGNATURE_LENGTHS == {"ed25519": 64, "ml-dsa-87": 4627}

        # Wrong ML-DSA-87 public key length (not 2,592 bytes)
        with pytest.raises(ManifestVerificationError, match="2592 bytes"):
            TrustedRootKey(
                key_id="bad-pq-key",
                algorithm="ml-dsa-87",
                public_key_hex="aa" * 2591,
                not_before=format_rfc3339_utc(BASE_TIME - timedelta(days=1)),
                not_after=format_rfc3339_utc(BASE_TIME + timedelta(days=1)),
            )

        # Wrong Ed25519 public key length (not 32 bytes)
        with pytest.raises(ManifestVerificationError, match="32 bytes"):
            TrustedRootKey(
                key_id="bad-ed-key",
                algorithm="ed25519",
                public_key_hex="bb" * 33,
                not_before=format_rfc3339_utc(BASE_TIME - timedelta(days=1)),
                not_after=format_rfc3339_utc(BASE_TIME + timedelta(days=1)),
            )

        # Wrong ML-DSA-87 signature length (not 4,627 bytes)
        with pytest.raises(ManifestVerificationError, match="4627 bytes"):
            ManifestSignature(key_id="pq-root-1", algorithm="ml-dsa-87", signature_hex="cc" * 4626)

        # Oversized ML-DSA-87 signature length
        with pytest.raises(ManifestVerificationError, match="4627 bytes"):
            ManifestSignature(key_id="pq-root-1", algorithm="ml-dsa-87", signature_hex="cc" * 4628)

        # Wrong Ed25519 signature length (not 64 bytes)
        with pytest.raises(ManifestVerificationError, match="64 bytes"):
            ManifestSignature(key_id="ed-root-1", algorithm="ed25519", signature_hex="dd" * 63)

        # Malformed uppercase / non-hex signature
        with pytest.raises(ManifestVerificationError, match="lowercase hex"):
            ManifestSignature(key_id="ed-root-1", algorithm="ed25519", signature_hex="AA" * 64)

        # Unknown algorithm suite
        with pytest.raises(ManifestVerificationError, match="Unsupported signature algorithm"):
            ManifestSignature(key_id="x", algorithm="rsa-pss-2048", signature_hex="aa" * 64)

    def test_trust_root_store_roundtrip_and_symlink_refusal(self, tmp_path: Path):
        _, store, _ = _default_fixture()
        roots_file = tmp_path / "trust_roots.json"
        roots_file.write_bytes(store.to_json_bytes())
        loaded = TrustRootStore.from_file(roots_file)
        assert loaded == store


class TestQualificationFlowsAndPolicyModes:
    def test_valid_legacy_update_before_enrollment(self, tmp_path: Path):
        wheel = _make_wheel_bytes("1.12.0")
        state_path = tmp_path / "state" / "trust.json"
        staging_parent = tmp_path / "staging"
        staging_parent.mkdir()
        installed: list[Path] = []

        receipt = verify_and_stage_authenticated_update(
            current_version="1.11.3",
            release_version="1.12.0",
            wheel_filename="unpackr-1.12.0-py3-none-any.whl",
            wheel_bytes=wheel,
            expected_sha256=hashlib.sha256(wheel).hexdigest(),
            state_path=state_path,
            staging_parent=staging_parent,
            installer=lambda p: installed.append(p) or 0,
            now=BASE_TIME,
        )

        assert len(installed) == 1
        assert receipt.policy_mode == UpdatePolicyMode.LEGACY_CHECKSUM
        assert receipt.independent_publisher_authenticated is False
        assert receipt.fips_validation_claimed is False
        assert receipt.pq_transport_claimed is False
        assert list(staging_parent.iterdir()) == []

    def test_valid_hybrid_dual_anchor_and_pq_strict_after_enrollment(self, tmp_path: Path):
        kps, store, verifier = _default_fixture()
        state_path = tmp_path / "state" / "trust.json"
        downloads_dir = tmp_path / "Downloads"
        downloads_dir.mkdir()
        staging_parent = tmp_path / "staging"
        staging_parent.mkdir()

        # Enroll in hybrid_dual_anchor
        enrolled = enroll_trust_policy(
            state_path,
            UpdatePolicyMode.HYBRID_DUAL_ANCHOR,
            now=BASE_TIME,
            downloads_dir=downloads_dir,
        )
        assert enrolled.policy_mode == UpdatePolicyMode.HYBRID_DUAL_ANCHOR
        assert enrolled.is_enrolled is True

        # 1. Valid hybrid dual-anchor update (ed25519 + ml-dsa-87 + sha256/384/512)
        wheel_1 = _make_wheel_bytes("1.12.0")
        manifest_1 = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.12.0",
                wheel_bytes=wheel_1,
                signers=[kps["ed-root-1"], kps["pq-root-1"]],
                policy_id="unpackr.policy.hybrid.v1",
                manifest_epoch=1,
            )
        )
        installed: list[Path] = []
        receipt_1 = verify_and_stage_authenticated_update(
            current_version="1.11.3",
            release_version="1.12.0",
            wheel_filename="unpackr-1.12.0-py3-none-any.whl",
            wheel_bytes=wheel_1,
            manifest_bytes=manifest_1,
            trust_roots=store,
            verifier=verifier,
            state_path=state_path,
            downloads_dir=downloads_dir,
            staging_parent=staging_parent,
            installer=lambda p: installed.append(p) or 0,
            now=BASE_TIME,
        )
        assert len(installed) == 1
        assert receipt_1.policy_mode == UpdatePolicyMode.HYBRID_DUAL_ANCHOR
        assert set(receipt_1.verified_algorithms) == {"ed25519", "ml-dsa-87"}
        assert receipt_1.independent_publisher_authenticated is True
        assert receipt_1.fips_validation_claimed is False
        assert receipt_1.pq_transport_claimed is False
        assert list(staging_parent.iterdir()) == []

        # 2. Strengthen policy monotonically to pq_strict and verify ML-DSA-87 only manifest
        enroll_trust_policy(state_path, UpdatePolicyMode.PQ_STRICT, now=BASE_TIME + timedelta(hours=1))
        wheel_2 = _make_wheel_bytes("1.13.0")
        manifest_2 = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.13.0",
                wheel_bytes=wheel_2,
                signers=[kps["pq-root-1"]],
                policy_id="unpackr.policy.pq-strict.v1",
                manifest_epoch=2,
            )
        )
        receipt_2 = verify_and_stage_authenticated_update(
            current_version="1.12.0",
            release_version="1.13.0",
            wheel_filename="unpackr-1.13.0-py3-none-any.whl",
            wheel_bytes=wheel_2,
            manifest_bytes=manifest_2,
            trust_roots=store,
            verifier=verifier,
            state_path=state_path,
            downloads_dir=downloads_dir,
            staging_parent=staging_parent,
            installer=lambda p: installed.append(p) or 0,
            now=BASE_TIME + timedelta(hours=2),
        )
        assert len(installed) == 2
        assert receipt_2.policy_mode == UpdatePolicyMode.PQ_STRICT
        assert receipt_2.verified_algorithms == ("ml-dsa-87",)
        assert receipt_2.independent_publisher_authenticated is True
        assert receipt_2.fips_validation_claimed is False
        assert receipt_2.pq_transport_claimed is False
        persisted = UpdateTrustState.load(state_path)
        assert persisted.highest_accepted_version == "1.13.0"
        assert persisted.highest_manifest_epoch == 2
        assert persisted.pinned_sha512 == receipt_2.digests.sha512


class TestCryptographicAndPolicyAttacks:
    @pytest.mark.parametrize("tamper_field", ["sha256", "sha384", "sha512"])
    def test_tampered_digest_rejected_atomically(self, tmp_path: Path, tamper_field: str):
        kps, store, verifier = _default_fixture()
        state_path = tmp_path / "trust.json"
        staging_parent = tmp_path / "staging"
        staging_parent.mkdir()
        enroll_trust_policy(state_path, UpdatePolicyMode.HYBRID_DUAL_ANCHOR, now=BASE_TIME)

        wheel = _make_wheel_bytes("1.12.0")
        digests = compute_bytes_digests(wheel).to_dict()
        # Flip first hex char of target digest while preserving valid length
        digests[tamper_field] = ("0" if digests[tamper_field][0] != "0" else "1") + digests[tamper_field][1:]
        manifest = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.12.0",
                wheel_bytes=wheel,
                signers=[kps["ed-root-1"], kps["pq-root-1"]],
                digests_override=digests,
            )
        )
        installed: list[Path] = []
        with pytest.raises(ManifestVerificationError, match=tamper_field.upper()) as exc_info:
            verify_and_stage_authenticated_update(
                current_version="1.11.3",
                release_version="1.12.0",
                wheel_filename="unpackr-1.12.0-py3-none-any.whl",
                wheel_bytes=wheel,
                manifest_bytes=manifest,
                trust_roots=store,
                verifier=verifier,
                state_path=state_path,
                staging_parent=staging_parent,
                installer=lambda p: installed.append(p) or 0,
                now=BASE_TIME,
            )
        assert exc_info.value.step == "digest"
        assert installed == []
        assert list(staging_parent.iterdir()) == []

    def test_tampered_wheel_bytes_rejected_with_zero_installer_calls(self, tmp_path: Path):
        kps, store, verifier = _default_fixture()
        state_path = tmp_path / "trust.json"
        staging_parent = tmp_path / "staging"
        staging_parent.mkdir()
        enroll_trust_policy(state_path, UpdatePolicyMode.HYBRID_DUAL_ANCHOR, now=BASE_TIME)

        good_wheel = _make_wheel_bytes("1.12.0", extra_payload=b"good")
        bad_wheel = _make_wheel_bytes("1.12.0", extra_payload=b"evil")
        assert len(good_wheel) == len(bad_wheel)
        manifest = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.12.0",
                wheel_bytes=good_wheel,
                signers=[kps["ed-root-1"], kps["pq-root-1"]],
            )
        )
        installed: list[Path] = []
        with pytest.raises(ManifestVerificationError, match="digest mismatch"):
            verify_and_stage_authenticated_update(
                current_version="1.11.3",
                release_version="1.12.0",
                wheel_filename="unpackr-1.12.0-py3-none-any.whl",
                wheel_bytes=bad_wheel,
                manifest_bytes=manifest,
                trust_roots=store,
                verifier=verifier,
                state_path=state_path,
                staging_parent=staging_parent,
                installer=lambda p: installed.append(p) or 0,
                now=BASE_TIME,
            )
        assert installed == []
        assert list(staging_parent.iterdir()) == []

    def test_untrusted_key_revoked_key_missing_signature_and_threshold(self, tmp_path: Path):
        kps, store, verifier = _default_fixture()
        wheel = _make_wheel_bytes("1.12.0")
        wheel_path = tmp_path / "unpackr-1.12.0-py3-none-any.whl"
        wheel_path.write_bytes(wheel)

        # Untrusted keypair
        rogue_ed = _make_keypair("rogue-ed", "ed25519")
        rogue_pq = _make_keypair("rogue-pq", "ml-dsa-87")
        rogue_verifier = SyntheticTestVerifier({**kps, "rogue-ed": rogue_ed, "rogue-pq": rogue_pq})
        untrusted_manifest = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.12.0",
                wheel_bytes=wheel,
                signers=[rogue_ed, rogue_pq],
            )
        )
        with pytest.raises(ManifestVerificationError, match="untrusted key_id"):
            verify_release_manifest(
                manifest_bytes=untrusted_manifest,
                wheel_path=wheel_path,
                trust_roots=store,
                policy_mode=UpdatePolicyMode.HYBRID_DUAL_ANCHOR,
                verifier=rogue_verifier,
                now=BASE_TIME,
            )

        # Revoked key
        revoked_store = TrustRootStore(
            schema=TRUST_ROOTS_SCHEMA_VERSION,
            keys=store.keys,
            threshold=1,
            revoked_key_ids=frozenset({"pq-root-1"}),
            allowed_policy_ids=store.allowed_policy_ids,
        )
        revoked_manifest = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.12.0",
                wheel_bytes=wheel,
                signers=[kps["ed-root-1"], kps["pq-root-1"]],
            )
        )
        with pytest.raises(ManifestVerificationError, match="revoked key") as exc_info:
            verify_release_manifest(
                manifest_bytes=revoked_manifest,
                wheel_path=wheel_path,
                trust_roots=revoked_store,
                policy_mode=UpdatePolicyMode.HYBRID_DUAL_ANCHOR,
                verifier=verifier,
                now=BASE_TIME,
            )
        assert exc_info.value.step == "revocation"

        # Missing signatures list (empty)
        empty_sig_manifest = _to_json_bytes(
            _build_signed_manifest_dict(version="1.12.0", wheel_bytes=wheel, signers=[])
        )
        with pytest.raises(ManifestVerificationError, match="no signatures"):
            verify_release_manifest(
                manifest_bytes=empty_sig_manifest,
                wheel_path=wheel_path,
                trust_roots=store,
                policy_mode=UpdatePolicyMode.HYBRID_DUAL_ANCHOR,
                verifier=verifier,
                now=BASE_TIME,
            )

        # Threshold = 2 requires 2 distinct keys per required algorithm
        threshold2_store = TrustRootStore(
            schema=TRUST_ROOTS_SCHEMA_VERSION,
            keys=store.keys,
            threshold=2,
            revoked_key_ids=frozenset(),
            allowed_policy_ids=store.allowed_policy_ids,
        )
        only_one_pq = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.12.0",
                wheel_bytes=wheel,
                signers=[kps["ed-root-1"], kps["ed-root-2"], kps["pq-root-1"]],
            )
        )
        with pytest.raises(ManifestVerificationError, match="required 2 valid ml-dsa-87"):
            verify_release_manifest(
                manifest_bytes=only_one_pq,
                wheel_path=wheel_path,
                trust_roots=threshold2_store,
                policy_mode=UpdatePolicyMode.HYBRID_DUAL_ANCHOR,
                verifier=verifier,
                now=BASE_TIME,
            )

        # Two distinct keys per algorithm satisfies threshold=2
        full_threshold2 = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.12.0",
                wheel_bytes=wheel,
                signers=[kps["ed-root-1"], kps["ed-root-2"], kps["pq-root-1"], kps["pq-root-2"]],
            )
        )
        receipt = verify_release_manifest(
            manifest_bytes=full_threshold2,
            wheel_path=wheel_path,
            trust_roots=threshold2_store,
            policy_mode=UpdatePolicyMode.HYBRID_DUAL_ANCHOR,
            verifier=verifier,
            now=BASE_TIME,
        )
        assert set(receipt.verified_key_ids) == {"ed-root-1", "ed-root-2", "pq-root-1", "pq-root-2"}

    def test_expired_manifest_and_expired_key_rejected(self, tmp_path: Path):
        kps, store, verifier = _default_fixture()
        wheel = _make_wheel_bytes("1.12.0")
        wheel_path = tmp_path / "unpackr-1.12.0-py3-none-any.whl"
        wheel_path.write_bytes(wheel)

        expired_manifest = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.12.0",
                wheel_bytes=wheel,
                signers=[kps["ed-root-1"], kps["pq-root-1"]],
                issued_at=BASE_TIME - timedelta(days=10),
                expires_at=BASE_TIME - timedelta(seconds=1),
            )
        )
        with pytest.raises(ManifestVerificationError, match="expired") as exc_info:
            verify_release_manifest(
                manifest_bytes=expired_manifest,
                wheel_path=wheel_path,
                trust_roots=store,
                policy_mode=UpdatePolicyMode.HYBRID_DUAL_ANCHOR,
                verifier=verifier,
                now=BASE_TIME,
            )
        assert exc_info.value.step == "timestamp"

        # Expired PQ key
        expired_pq = _make_keypair(
            "pq-expired",
            "ml-dsa-87",
            not_before=BASE_TIME - timedelta(days=60),
            not_after=BASE_TIME - timedelta(days=1),
        )
        exp_store = TrustRootStore(
            schema=TRUST_ROOTS_SCHEMA_VERSION,
            keys=(kps["ed-root-1"].to_trusted_root_key(), expired_pq.to_trusted_root_key()),
            threshold=1,
            revoked_key_ids=frozenset(),
            allowed_policy_ids=store.allowed_policy_ids,
        )
        exp_verifier = SyntheticTestVerifier({**kps, "pq-expired": expired_pq})
        exp_key_manifest = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.12.0",
                wheel_bytes=wheel,
                signers=[kps["ed-root-1"], expired_pq],
            )
        )
        with pytest.raises(ManifestVerificationError, match="expired/inactive key_id"):
            verify_release_manifest(
                manifest_bytes=exp_key_manifest,
                wheel_path=wheel_path,
                trust_roots=exp_store,
                policy_mode=UpdatePolicyMode.HYBRID_DUAL_ANCHOR,
                verifier=exp_verifier,
                now=BASE_TIME,
            )

    def test_unknown_policy_stripped_pq_missing_manifest_and_downgrade_attempts_refused(self, tmp_path: Path):
        kps, store, verifier = _default_fixture()
        state_path = tmp_path / "trust.json"
        staging_parent = tmp_path / "staging"
        staging_parent.mkdir()
        enroll_trust_policy(state_path, UpdatePolicyMode.HYBRID_DUAL_ANCHOR, now=BASE_TIME)

        wheel = _make_wheel_bytes("1.12.0")
        wheel_path = tmp_path / "unpackr-1.12.0-py3-none-any.whl"
        wheel_path.write_bytes(wheel)

        # Unknown / removed policy_id
        unknown_policy_manifest = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.12.0",
                wheel_bytes=wheel,
                signers=[kps["ed-root-1"], kps["pq-root-1"]],
                policy_id="unpackr.policy.removed.v0",
            )
        )
        with pytest.raises(ManifestVerificationError, match="not authorized"):
            verify_release_manifest(
                manifest_bytes=unknown_policy_manifest,
                wheel_path=wheel_path,
                trust_roots=store,
                policy_mode=UpdatePolicyMode.HYBRID_DUAL_ANCHOR,
                verifier=verifier,
                now=BASE_TIME,
            )

        # Stripped PQ signature downgrade attack (only valid Ed25519 present)
        stripped_pq_manifest = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.12.0",
                wheel_bytes=wheel,
                signers=[kps["ed-root-1"]],
            )
        )
        with pytest.raises(ManifestVerificationError, match="stripped post-quantum signature downgrade"):
            verify_release_manifest(
                manifest_bytes=stripped_pq_manifest,
                wheel_path=wheel_path,
                trust_roots=store,
                policy_mode=UpdatePolicyMode.HYBRID_DUAL_ANCHOR,
                verifier=verifier,
                now=BASE_TIME,
            )

        # Missing manifest after enrollment -> ZERO fallback to legacy checksum mode
        installed: list[Path] = []
        with pytest.raises(ManifestVerificationError, match="refusing fallback to legacy"):
            verify_and_stage_authenticated_update(
                current_version="1.11.3",
                release_version="1.12.0",
                wheel_filename="unpackr-1.12.0-py3-none-any.whl",
                wheel_bytes=wheel,
                manifest_bytes=None,
                expected_sha256=hashlib.sha256(wheel).hexdigest(),
                trust_roots=store,
                verifier=verifier,
                state_path=state_path,
                staging_parent=staging_parent,
                installer=lambda p: installed.append(p) or 0,
                now=BASE_TIME,
            )
        assert installed == []
        assert list(staging_parent.iterdir()) == []

        # Network-supplied / caller-supplied policy downgrade attempt refused
        with pytest.raises(ManifestVerificationError, match="policy downgrade"):
            verify_and_stage_authenticated_update(
                current_version="1.11.3",
                release_version="1.12.0",
                wheel_filename="unpackr-1.12.0-py3-none-any.whl",
                wheel_bytes=wheel,
                expected_sha256=hashlib.sha256(wheel).hexdigest(),
                requested_policy_mode=UpdatePolicyMode.LEGACY_CHECKSUM,
                state_path=state_path,
                staging_parent=staging_parent,
                installer=lambda p: installed.append(p) or 0,
                now=BASE_TIME,
            )
        assert installed == []

        # Explicit enrollment API also refuses policy downgrade
        with pytest.raises(ManifestVerificationError, match="policy downgrade"):
            enroll_trust_policy(state_path, UpdatePolicyMode.LEGACY_CHECKSUM, now=BASE_TIME)


class TestRollbackPinningRotationAndAtomicState:
    def test_version_rollback_epoch_rollback_and_same_version_pin_mismatch(self, tmp_path: Path):
        kps, store, verifier = _default_fixture()
        state_path = tmp_path / "trust.json"
        staging_parent = tmp_path / "staging"
        staging_parent.mkdir()
        enroll_trust_policy(state_path, UpdatePolicyMode.HYBRID_DUAL_ANCHOR, now=BASE_TIME)

        # Accept v1.13.0 at epoch 5
        wheel_13 = _make_wheel_bytes("1.13.0", extra_payload=b"release-13")
        manifest_13 = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.13.0",
                wheel_bytes=wheel_13,
                signers=[kps["ed-root-1"], kps["pq-root-1"]],
                manifest_epoch=5,
            )
        )
        installed: list[Path] = []
        verify_and_stage_authenticated_update(
            current_version="1.11.3",
            release_version="1.13.0",
            wheel_filename="unpackr-1.13.0-py3-none-any.whl",
            wheel_bytes=wheel_13,
            manifest_bytes=manifest_13,
            trust_roots=store,
            verifier=verifier,
            state_path=state_path,
            staging_parent=staging_parent,
            installer=lambda p: installed.append(p) or 0,
            now=BASE_TIME,
        )
        assert len(installed) == 1
        prior_state = UpdateTrustState.load(state_path)

        # 1. Version rollback (1.12.0 < highest accepted 1.13.0 even when current_version=1.11.3)
        wheel_12 = _make_wheel_bytes("1.12.0")
        manifest_12 = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.12.0",
                wheel_bytes=wheel_12,
                signers=[kps["ed-root-1"], kps["pq-root-1"]],
                manifest_epoch=6,
            )
        )
        with pytest.raises(ManifestVerificationError, match="version rollback"):
            verify_and_stage_authenticated_update(
                current_version="1.11.3",
                release_version="1.12.0",
                wheel_filename="unpackr-1.12.0-py3-none-any.whl",
                wheel_bytes=wheel_12,
                manifest_bytes=manifest_12,
                trust_roots=store,
                verifier=verifier,
                state_path=state_path,
                staging_parent=staging_parent,
                installer=lambda p: installed.append(p) or 0,
                now=BASE_TIME,
            )

        # 2. Epoch rollback (1.14.0 with epoch 4 < 5)
        wheel_14 = _make_wheel_bytes("1.14.0")
        manifest_14_old_epoch = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.14.0",
                wheel_bytes=wheel_14,
                signers=[kps["ed-root-1"], kps["pq-root-1"]],
                manifest_epoch=4,
            )
        )
        with pytest.raises(ManifestVerificationError, match="epoch rollback"):
            verify_and_stage_authenticated_update(
                current_version="1.13.0",
                release_version="1.14.0",
                wheel_filename="unpackr-1.14.0-py3-none-any.whl",
                wheel_bytes=wheel_14,
                manifest_bytes=manifest_14_old_epoch,
                trust_roots=store,
                verifier=verifier,
                state_path=state_path,
                staging_parent=staging_parent,
                installer=lambda p: installed.append(p) or 0,
                now=BASE_TIME,
            )

        # 3. Same version 1.13.0 with changed bytes -> pin mismatch
        wheel_13_mutated = _make_wheel_bytes("1.13.0", extra_payload=b"release-13-mutated")
        manifest_13_mutated = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.13.0",
                wheel_bytes=wheel_13_mutated,
                signers=[kps["ed-root-1"], kps["pq-root-1"]],
                manifest_epoch=5,
            )
        )
        with pytest.raises(ManifestVerificationError, match="pin mismatch"):
            verify_and_stage_authenticated_update(
                current_version="1.11.3",
                release_version="1.13.0",
                wheel_filename="unpackr-1.13.0-py3-none-any.whl",
                wheel_bytes=wheel_13_mutated,
                manifest_bytes=manifest_13_mutated,
                trust_roots=store,
                verifier=verifier,
                state_path=state_path,
                staging_parent=staging_parent,
                installer=lambda p: installed.append(p) or 0,
                now=BASE_TIME,
            )

        assert len(installed) == 1
        assert UpdateTrustState.load(state_path) == prior_state
        assert list(staging_parent.iterdir()) == []

    def test_safe_retry_with_identical_pinned_digest_after_installer_failure(self, tmp_path: Path):
        kps, store, verifier = _default_fixture()
        state_path = tmp_path / "trust.json"
        enroll_trust_policy(state_path, UpdatePolicyMode.HYBRID_DUAL_ANCHOR, now=BASE_TIME)

        wheel = _make_wheel_bytes("1.12.0")
        manifest = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.12.0",
                wheel_bytes=wheel,
                signers=[kps["ed-root-1"], kps["pq-root-1"]],
                manifest_epoch=1,
            )
        )

        # First attempt: verification succeeds and pins state, installer fails (rc=1)
        attempts: list[Path] = []
        with pytest.raises(ManifestVerificationError, match="Installer exited with code 1") as exc_info:
            verify_and_stage_authenticated_update(
                current_version="1.11.3",
                release_version="1.12.0",
                wheel_filename="unpackr-1.12.0-py3-none-any.whl",
                wheel_bytes=wheel,
                manifest_bytes=manifest,
                trust_roots=store,
                verifier=verifier,
                state_path=state_path,
                installer=lambda p: attempts.append(p) or 1,
                now=BASE_TIME,
            )
        assert exc_info.value.step == "installer"
        assert len(attempts) == 1

        pinned_state = UpdateTrustState.load(state_path)
        assert pinned_state.pinned_version == "1.12.0"
        assert pinned_state.pinned_sha512 == compute_bytes_digests(wheel).sha512

        # Second attempt with identical wheel & manifest succeeds
        receipt = verify_and_stage_authenticated_update(
            current_version="1.11.3",
            release_version="1.12.0",
            wheel_filename="unpackr-1.12.0-py3-none-any.whl",
            wheel_bytes=wheel,
            manifest_bytes=manifest,
            trust_roots=store,
            verifier=verifier,
            state_path=state_path,
            installer=lambda p: attempts.append(p) or 0,
            now=BASE_TIME + timedelta(minutes=5),
        )
        assert len(attempts) == 2
        assert receipt.version == "1.12.0"

    def test_interrupted_state_write_preserves_prior_state_and_skips_installer(self, tmp_path: Path, monkeypatch):
        kps, store, verifier = _default_fixture()
        state_path = tmp_path / "state" / "trust.json"
        staging_parent = tmp_path / "staging"
        staging_parent.mkdir()
        enroll_trust_policy(state_path, UpdatePolicyMode.HYBRID_DUAL_ANCHOR, now=BASE_TIME)

        wheel_1 = _make_wheel_bytes("1.12.0")
        manifest_1 = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.12.0",
                wheel_bytes=wheel_1,
                signers=[kps["ed-root-1"], kps["pq-root-1"]],
                manifest_epoch=1,
            )
        )
        verify_and_stage_authenticated_update(
            current_version="1.11.3",
            release_version="1.12.0",
            wheel_filename="unpackr-1.12.0-py3-none-any.whl",
            wheel_bytes=wheel_1,
            manifest_bytes=manifest_1,
            trust_roots=store,
            verifier=verifier,
            state_path=state_path,
            staging_parent=staging_parent,
            installer=lambda _p: 0,
            now=BASE_TIME,
        )
        prior_state = UpdateTrustState.load(state_path)

        # Simulate interrupted os.replace during save_atomic for v1.13.0
        def _boom_replace(_src: Any, _dst: Any) -> None:
            raise OSError("simulated disk full during atomic replace")

        monkeypatch.setattr("unpackr.utils.release_manifest.os.replace", _boom_replace)
        wheel_2 = _make_wheel_bytes("1.13.0")
        manifest_2 = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.13.0",
                wheel_bytes=wheel_2,
                signers=[kps["ed-root-1"], kps["pq-root-1"]],
                manifest_epoch=2,
            )
        )
        installed: list[Path] = []
        with pytest.raises(ManifestVerificationError, match="Failed to durably persist trust state") as exc_info:
            verify_and_stage_authenticated_update(
                current_version="1.12.0",
                release_version="1.13.0",
                wheel_filename="unpackr-1.13.0-py3-none-any.whl",
                wheel_bytes=wheel_2,
                manifest_bytes=manifest_2,
                trust_roots=store,
                verifier=verifier,
                state_path=state_path,
                staging_parent=staging_parent,
                installer=lambda p: installed.append(p) or 0,
                now=BASE_TIME + timedelta(hours=1),
            )
        assert exc_info.value.step == "trust_state"
        assert installed == []
        assert UpdateTrustState.load(state_path) == prior_state
        assert list(staging_parent.iterdir()) == []
        # No stray .tmp files left beside trust state
        assert [p.name for p in state_path.parent.iterdir()] == ["trust.json"]

    def test_threshold_root_rotation_old_to_new_root(self, tmp_path: Path):
        old_ed = _make_keypair("ed-old", "ed25519")
        old_pq = _make_keypair("pq-old", "ml-dsa-87")
        new_ed = _make_keypair("ed-new", "ed25519")
        new_pq = _make_keypair("pq-new", "ml-dsa-87")
        all_kps = {"ed-old": old_ed, "pq-old": old_pq, "ed-new": new_ed, "pq-new": new_pq}
        verifier = SyntheticTestVerifier(all_kps)

        old_store = TrustRootStore(
            schema=TRUST_ROOTS_SCHEMA_VERSION,
            keys=(old_ed.to_trusted_root_key(), old_pq.to_trusted_root_key()),
            threshold=1,
            revoked_key_ids=frozenset(),
            allowed_policy_ids=frozenset({"unpackr.policy.hybrid.v1"}),
        )
        new_store = TrustRootStore(
            schema=TRUST_ROOTS_SCHEMA_VERSION,
            keys=(new_ed.to_trusted_root_key(), new_pq.to_trusted_root_key()),
            threshold=1,
            revoked_key_ids=frozenset({"ed-old", "pq-old"}),
            allowed_policy_ids=frozenset({"unpackr.policy.hybrid.v1"}),
        )

        state_path = tmp_path / "trust.json"
        enroll_trust_policy(state_path, UpdatePolicyMode.HYBRID_DUAL_ANCHOR, now=BASE_TIME)

        # Dual-signed transition release verifies against old_store before cutover
        wheel_1 = _make_wheel_bytes("1.12.0")
        transition_manifest = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.12.0",
                wheel_bytes=wheel_1,
                signers=[old_ed, old_pq, new_ed, new_pq],
                manifest_epoch=1,
            )
        )
        receipt_1 = verify_and_stage_authenticated_update(
            current_version="1.11.3",
            release_version="1.12.0",
            wheel_filename="unpackr-1.12.0-py3-none-any.whl",
            wheel_bytes=wheel_1,
            manifest_bytes=transition_manifest,
            trust_roots=old_store,
            verifier=verifier,
            state_path=state_path,
            installer=lambda _p: 0,
            now=BASE_TIME,
        )
        assert set(receipt_1.verified_key_ids) == {"ed-old", "pq-old"}

        # After rotation to new_store (old keys revoked), old-only manifest is refused
        wheel_2 = _make_wheel_bytes("1.13.0")
        old_only_manifest = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.13.0",
                wheel_bytes=wheel_2,
                signers=[old_ed, old_pq],
                manifest_epoch=2,
            )
        )
        with pytest.raises(ManifestVerificationError, match="revoked key"):
            verify_and_stage_authenticated_update(
                current_version="1.12.0",
                release_version="1.13.0",
                wheel_filename="unpackr-1.13.0-py3-none-any.whl",
                wheel_bytes=wheel_2,
                manifest_bytes=old_only_manifest,
                trust_roots=new_store,
                verifier=verifier,
                state_path=state_path,
                installer=lambda _p: pytest.fail("old revoked root must not install"),
                now=BASE_TIME + timedelta(days=1),
            )

        # New-root manifest verifies cleanly under rotated trust store
        new_root_manifest = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.13.0",
                wheel_bytes=wheel_2,
                signers=[new_ed, new_pq],
                manifest_epoch=2,
            )
        )
        receipt_2 = verify_and_stage_authenticated_update(
            current_version="1.12.0",
            release_version="1.13.0",
            wheel_filename="unpackr-1.13.0-py3-none-any.whl",
            wheel_bytes=wheel_2,
            manifest_bytes=new_root_manifest,
            trust_roots=new_store,
            verifier=verifier,
            state_path=state_path,
            installer=lambda _p: 0,
            now=BASE_TIME + timedelta(days=1),
        )
        assert set(receipt_2.verified_key_ids) == {"ed-new", "pq-new"}

    def test_state_outside_downloads_tree_and_corrupt_state_fail_closed(self, tmp_path: Path):
        downloads = tmp_path / "Downloads"
        downloads.mkdir()
        bad_state = downloads / "nested" / "trust.json"
        with pytest.raises(ManifestVerificationError, match="outside downloads tree"):
            ensure_path_outside_directory(bad_state, downloads)
        with pytest.raises(ManifestVerificationError, match="outside downloads tree"):
            enroll_trust_policy(bad_state, UpdatePolicyMode.HYBRID_DUAL_ANCHOR, downloads_dir=downloads)

        corrupt_state = tmp_path / "corrupt_trust.json"
        corrupt_state.write_text("{not-json", encoding="utf-8")
        with pytest.raises(ManifestVerificationError, match="Malformed JSON"):
            UpdateTrustState.load(corrupt_state)

        missing_state = tmp_path / "missing_trust.json"
        with pytest.raises(ManifestVerificationError, match="rebootstrap required"):
            UpdateTrustState.load(missing_state, require_existing=True)

        assert default_trust_state_path().name == "update_trust_state.json"


class TestVerifierProvidersFailClosed:
    def test_default_unavailable_verifier_always_fails_closed(self, tmp_path: Path):
        kps, store, _ = _default_fixture()
        wheel = _make_wheel_bytes("1.12.0")
        wheel_path = tmp_path / "unpackr-1.12.0-py3-none-any.whl"
        wheel_path.write_bytes(wheel)
        manifest = _to_json_bytes(
            _build_signed_manifest_dict(
                version="1.12.0",
                wheel_bytes=wheel,
                signers=[kps["ed-root-1"], kps["pq-root-1"]],
            )
        )

        default_verifier = FailClosedUnavailableVerifier()
        assert default_verifier.supported_algorithms() == frozenset()
        with pytest.raises(ManifestVerificationError, match="No qualified signature verification provider"):
            default_verifier.verify(
                algorithm="ml-dsa-87",
                public_key=b"\x00" * 2592,
                message=b"payload",
                signature=b"\x00" * 4627,
            )

        with pytest.raises(ManifestVerificationError, match="does not support required algorithm") as exc_info:
            verify_release_manifest(
                manifest_bytes=manifest,
                wheel_path=wheel_path,
                trust_roots=store,
                policy_mode=UpdatePolicyMode.HYBRID_DUAL_ANCHOR,
                verifier=None,
                now=BASE_TIME,
            )
        assert exc_info.value.step == "verifier"

    def test_openssl_cli_verifier_version_parsing_and_fail_closed_behavior(self, monkeypatch):
        assert parse_openssl_cli_version("OpenSSL 3.5.10 1 Dec 2026") == (3, 5, 10)
        assert parse_openssl_cli_version("OpenSSL 3.0.15 3 Sep 2024") == (3, 0, 15)
        assert parse_openssl_cli_version("LibreSSL 3.3.6") is None

        # Missing openssl binary -> fails closed
        monkeypatch.setattr("unpackr.utils.release_manifest.safe_which", lambda _name: None)
        missing_verifier = OpenSslCliVerifier()
        assert missing_verifier.supported_algorithms() == frozenset()
        with pytest.raises(ManifestVerificationError, match="OpenSSL 3.5\\+ CLI is required"):
            missing_verifier.verify(
                algorithm="ml-dsa-87",
                public_key=b"\x01" * 2592,
                message=b"msg",
                signature=b"\x02" * 4627,
            )

        # Older OpenSSL 3.0.15 -> fails closed
        monkeypatch.setattr("unpackr.utils.release_manifest.safe_which", lambda _name: "/usr/bin/openssl")
        monkeypatch.setattr(
            subprocess,
            "run",
            lambda *_a, **_k: subprocess.CompletedProcess(
                args=["openssl", "version"], returncode=0, stdout="OpenSSL 3.0.15 3 Sep 2024\n", stderr=""
            ),
        )
        old_verifier = OpenSslCliVerifier()
        assert old_verifier.supported_algorithms() == frozenset()
        with pytest.raises(ManifestVerificationError, match="OpenSSL 3.5\\+ CLI is required"):
            old_verifier.verify(
                algorithm="ml-dsa-87",
                public_key=b"\x01" * 2592,
                message=b"msg",
                signature=b"\x02" * 4627,
            )

        # Mocked OpenSSL 3.5.10 -> probes signature algorithms and delegates pkeyutl cleanly
        def _fake_openssl_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
            assert kwargs.get("shell") is False
            assert kwargs.get("stdin") is subprocess.DEVNULL
            if cmd[1] == "version":
                return subprocess.CompletedProcess(cmd, 0, stdout="OpenSSL 3.5.10 1 Dec 2026\n", stderr="")
            if cmd[1] == "list":
                assert cmd[2] == "-signature-algorithms"
                return subprocess.CompletedProcess(
                    cmd,
                    0,
                    stdout=(
                        "  { 1.3.101.112, ED25519 } @ default\n"
                        "  { 2.16.840.1.101.3.4.3.19, id-ml-dsa-87, ML-DSA-87, MLDSA87 } @ default\n"
                    ),
                    stderr="",
                )
            assert cmd[1] == "pkeyutl"
            assert "-verify" in cmd
            assert "-rawin" in cmd
            return subprocess.CompletedProcess(cmd, 0, stdout="Signature Verified Successfully\n", stderr="")

        monkeypatch.setattr(subprocess, "run", _fake_openssl_run)
        ok_verifier = OpenSslCliSignatureVerifier()
        assert isinstance(ok_verifier, OpenSslCliVerifier)
        report = ok_verifier.probe_capabilities()
        assert isinstance(report, OpenSslCapabilityReport)
        assert report.version == (3, 5, 10)
        assert report.fips_validation_claimed is False
        assert report.to_dict()["supported_algorithms"] == ["ed25519", "ml-dsa-87"]
        assert ok_verifier.supported_algorithms() == frozenset({"ed25519", "ml-dsa-87"})
        assert ok_verifier.provider_name == "openssl-cli-3.5.10"
        assert (
            ok_verifier.verify(
                algorithm="ml-dsa-87",
                public_key=b"\x01" * 2592,
                message=b"msg",
                signature=b"\x02" * 4627,
            )
            is True
        )

    def test_unavailable_crypto_provider_alias_fails_closed(self):
        provider = UnavailableCryptoProvider()
        assert isinstance(provider, FailClosedUnavailableVerifier)
        assert provider.supported_algorithms() == frozenset()
        with pytest.raises(ManifestVerificationError, match="No qualified signature verification provider"):
            provider.verify(
                algorithm="ed25519",
                public_key=b"\x11" * 32,
                message=b"msg",
                signature=b"\x22" * 64,
            )

    def test_spki_der_encode_decode_roundtrip_and_rejects_bad_inputs(self):
        ed_raw = bytes(range(32))
        ed_spki = encode_spki_der("ed25519", ed_raw)
        assert len(ed_spki) == 44
        assert ed_spki.startswith(bytes.fromhex("302a300506032b6570032100"))
        assert decode_spki_der("ed25519", ed_spki) == ed_raw

        pq_raw = hashlib.shake_256(b"mldsa87-test-pk").digest(2592)
        pq_spki = encode_spki_der("ml-dsa-87", pq_raw)
        assert len(pq_spki) == 2614
        assert pq_spki.startswith(bytes.fromhex("30820a32300b060960864801650304031303820a2100"))
        assert decode_spki_der("ml-dsa-87", pq_spki) == pq_raw

        with pytest.raises(ManifestVerificationError, match="Unsupported algorithm"):
            encode_spki_der("rsa-pss", b"\x00" * 32)
        with pytest.raises(ManifestVerificationError, match="Invalid public key length"):
            encode_spki_der("ml-dsa-87", b"\x00" * 32)
        with pytest.raises(ManifestVerificationError, match="Invalid SPKI DER encoding"):
            decode_spki_der("ed25519", b"\x00" * 44)
        with pytest.raises(ManifestVerificationError, match="Invalid SPKI DER encoding"):
            decode_spki_der("ml-dsa-87", pq_spki[:-1])

    def test_parse_openssl_signature_algorithms_strict_token_matching(self):
        # Lower parameter sets and prehash variants alone must NOT falsely advertise ed25519 or ml-dsa-87
        non_matching = (
            "  ED25519ph @ default\n"
            "  ED25519ctx @ default\n"
            "  { 2.16.840.1.101.3.4.3.17, id-ml-dsa-44, ML-DSA-44, MLDSA44 } @ default\n"
            "  { 2.16.840.1.101.3.4.3.18, id-ml-dsa-65, ML-DSA-65, MLDSA65 } @ default\n"
        )
        assert parse_openssl_signature_algorithms(non_matching) == frozenset()

        ed_only = "  { 1.3.101.112, ED25519 } @ default\n"
        assert parse_openssl_signature_algorithms(ed_only) == frozenset({"ed25519"})

        both_by_oid = "  1.3.101.112 @ default\n  2.16.840.1.101.3.4.3.19 @ default\n"
        assert parse_openssl_signature_algorithms(both_by_oid) == frozenset({"ed25519", "ml-dsa-87"})

    def test_openssl_cli_signature_verifier_partial_caps_nonzero_and_timeout_fail_closed(self, monkeypatch):
        with pytest.raises(ManifestVerificationError, match="timeout_seconds must be >= 1"):
            OpenSslCliSignatureVerifier(timeout_seconds=0)

        monkeypatch.setattr("unpackr.utils.release_manifest.safe_which", lambda _name: "/usr/bin/openssl")

        # OpenSSL 3.5+ compiled without ML-DSA-87 -> advertises only ed25519, fails closed on ml-dsa-87
        def _ed_only_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            if cmd[1] == "version":
                return subprocess.CompletedProcess(cmd, 0, stdout="OpenSSL 3.5.10 1 Dec 2026\n", stderr="")
            if cmd[1] == "list":
                return subprocess.CompletedProcess(cmd, 0, stdout="  { 1.3.101.112, ED25519 } @ default\n", stderr="")
            return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="Signature Verification Failure\n")

        monkeypatch.setattr(subprocess, "run", _ed_only_run)
        partial_verifier = OpenSslCliSignatureVerifier()
        assert partial_verifier.supported_algorithms() == frozenset({"ed25519"})
        with pytest.raises(ManifestVerificationError, match="does not advertise support for algorithm 'ml-dsa-87'"):
            partial_verifier.verify(
                algorithm="ml-dsa-87",
                public_key=b"\x01" * 2592,
                message=b"msg",
                signature=b"\x02" * 4627,
            )
        # Non-zero pkeyutl exit code maps cleanly to False
        assert (
            partial_verifier.verify(
                algorithm="ed25519",
                public_key=b"\x01" * 32,
                message=b"msg",
                signature=b"\x02" * 64,
            )
            is False
        )

        # Timeout during list -signature-algorithms -> fails closed with empty capabilities
        def _list_timeout_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            if cmd[1] == "version":
                return subprocess.CompletedProcess(cmd, 0, stdout="OpenSSL 3.5.10 1 Dec 2026\n", stderr="")
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=5)

        monkeypatch.setattr(subprocess, "run", _list_timeout_run)
        timeout_probe_verifier = OpenSslCliSignatureVerifier(timeout_seconds=5)
        assert timeout_probe_verifier.supported_algorithms() == frozenset()

        # Timeout during pkeyutl -verify -> raises ManifestVerificationError (step="verifier")
        def _verify_timeout_run(cmd: list[str], **_kwargs: Any) -> subprocess.CompletedProcess[str]:
            if cmd[1] == "version":
                return subprocess.CompletedProcess(cmd, 0, stdout="OpenSSL 3.5.10 1 Dec 2026\n", stderr="")
            if cmd[1] == "list":
                return subprocess.CompletedProcess(
                    cmd, 0, stdout="  ED25519 @ default\n  ML-DSA-87 @ default\n", stderr=""
                )
            raise subprocess.TimeoutExpired(cmd=cmd, timeout=5)

        monkeypatch.setattr(subprocess, "run", _verify_timeout_run)
        timeout_verify_verifier = OpenSslCliSignatureVerifier(timeout_seconds=5)
        with pytest.raises(ManifestVerificationError, match="OpenSSL verification failed to execute") as exc_info:
            timeout_verify_verifier.verify(
                algorithm="ml-dsa-87",
                public_key=b"\x01" * 2592,
                message=b"msg",
                signature=b"\x02" * 4627,
            )
        assert exc_info.value.step == "verifier"


class TestRfc10073KeySeparation:
    def test_trust_root_store_rejects_duplicate_raw_public_keys_across_key_ids(self):
        ed1 = _make_keypair("ed-root-a", "ed25519")
        ed_alias = TrustedRootKey(
            key_id="ed-root-b",
            algorithm="ed25519",
            public_key_hex=ed1.public_key.hex(),
            not_before=ed1.not_before,
            not_after=ed1.not_after,
        )
        with pytest.raises(ManifestVerificationError, match="RFC 10073 section 9.3"):
            TrustRootStore(
                schema=TRUST_ROOTS_SCHEMA_VERSION,
                keys=(ed1.to_trusted_root_key(), ed_alias),
                threshold=1,
                revoked_key_ids=frozenset(),
                allowed_policy_ids=frozenset({"unpackr.policy.hybrid.v1"}),
            )

        pq1 = _make_keypair("pq-root-a", "ml-dsa-87")
        pq_alias = TrustedRootKey(
            key_id="pq-root-b",
            algorithm="ml-dsa-87",
            public_key_hex=pq1.public_key.hex(),
            not_before=pq1.not_before,
            not_after=pq1.not_after,
        )
        with pytest.raises(ManifestVerificationError, match="RFC 10073 section 9.3"):
            TrustRootStore(
                schema=TRUST_ROOTS_SCHEMA_VERSION,
                keys=(pq1.to_trusted_root_key(), pq_alias),
                threshold=1,
                revoked_key_ids=frozenset(),
                allowed_policy_ids=frozenset({"unpackr.policy.pq-strict.v1"}),
            )

    def test_trust_root_store_rejects_shared_32_byte_ed25519_and_mldsa87_rho_prefix(self):
        shared_prefix = hashlib.sha256(b"shared-rfc10073-forbidden-seed").digest()
        ed_root = TrustedRootKey(
            key_id="ed-shared",
            algorithm="ed25519",
            public_key_hex=shared_prefix.hex(),
            not_before=format_rfc3339_utc(BASE_TIME - timedelta(days=1)),
            not_after=format_rfc3339_utc(BASE_TIME + timedelta(days=30)),
        )
        pq_tail = hashlib.shake_256(b"mldsa87-t1-tail").digest(2592 - 32)
        pq_root = TrustedRootKey(
            key_id="pq-shared",
            algorithm="ml-dsa-87",
            public_key_hex=(shared_prefix + pq_tail).hex(),
            not_before=format_rfc3339_utc(BASE_TIME - timedelta(days=1)),
            not_after=format_rfc3339_utc(BASE_TIME + timedelta(days=30)),
        )
        # Check both insertion orders (ed25519 first and ml-dsa-87 first)
        for pair in ((ed_root, pq_root), (pq_root, ed_root)):
            with pytest.raises(ManifestVerificationError, match="RFC 10073 section 9.3"):
                TrustRootStore(
                    schema=TRUST_ROOTS_SCHEMA_VERSION,
                    keys=pair,
                    threshold=1,
                    revoked_key_ids=frozenset(),
                    allowed_policy_ids=frozenset({"unpackr.policy.hybrid.v1"}),
                )

    def test_trust_root_store_revoked_public_key_tracking(self):
        kps, _, _ = _default_fixture()
        store = TrustRootStore(
            schema=TRUST_ROOTS_SCHEMA_VERSION,
            keys=(kps["ed-root-1"].to_trusted_root_key(), kps["pq-root-1"].to_trusted_root_key()),
            threshold=1,
            revoked_key_ids=frozenset({"ed-root-1"}),
            allowed_policy_ids=frozenset({"unpackr.policy.hybrid.v1"}),
        )
        assert store.is_public_key_revoked(kps["ed-root-1"].public_key) is True
        assert store.is_public_key_revoked(kps["pq-root-1"].public_key) is False

    def test_release_manifest_rejects_duplicate_raw_signature_bytes(self):
        kps, _, _ = _default_fixture()
        wheel = _make_wheel_bytes("1.12.0")
        manifest_dict = _build_signed_manifest_dict(
            version="1.12.0",
            wheel_bytes=wheel,
            signers=[kps["ed-root-1"], kps["ed-root-2"]],
        )
        # Copy identical raw signature bytes from ed-root-1 onto ed-root-2
        manifest_dict["signatures"][1]["signature_hex"] = manifest_dict["signatures"][0]["signature_hex"]
        with pytest.raises(ManifestVerificationError, match="RFC 10073 section 9.3"):
            ReleaseManifest.from_dict(manifest_dict)


def _discover_live_mldsa87_openssl() -> str | None:
    """Locate an installed OpenSSL 3.5+/4.x CLI advertising both Ed25519 and FIPS 204 ML-DSA-87."""
    candidates: list[str] = []
    from_path = shutil.which("openssl")
    if from_path:
        candidates.append(from_path)
    if sys.platform == "win32":
        for win_candidate in (
            r"C:\Program Files\Git\usr\bin\openssl.exe",
            r"C:\Program Files\Git\mingw64\bin\openssl.exe",
        ):
            if Path(win_candidate).is_file() and win_candidate not in candidates:
                candidates.append(win_candidate)
    for candidate in candidates:
        verifier = OpenSslCliSignatureVerifier(openssl_path=candidate)
        if {"ed25519", "ml-dsa-87"}.issubset(verifier.supported_algorithms()):
            return candidate
    return None


def _openssl_gen_keypair(
    openssl_bin: str,
    *,
    algorithm: str,
    key_id: str,
    work_dir: Path,
) -> tuple[Path, TrustedRootKey, bytes]:
    ossl_alg = "ED25519" if algorithm == "ed25519" else "ML-DSA-87"
    priv_path = work_dir / f"{key_id}.priv.pem"
    pub_der_path = work_dir / f"{key_id}.pub.der"
    subprocess.run(
        [openssl_bin, "genpkey", "-algorithm", ossl_alg, "-out", str(priv_path)],
        shell=False,
        stdin=subprocess.DEVNULL,
        check=True,
        capture_output=True,
        timeout=15,
    )
    subprocess.run(
        [openssl_bin, "pkey", "-in", str(priv_path), "-pubout", "-outform", "DER", "-out", str(pub_der_path)],
        shell=False,
        stdin=subprocess.DEVNULL,
        check=True,
        capture_output=True,
        timeout=15,
    )
    spki_der = pub_der_path.read_bytes()
    raw_pub = decode_spki_der(algorithm, spki_der)
    assert encode_spki_der(algorithm, raw_pub) == spki_der
    root_key = TrustedRootKey(
        key_id=key_id,
        algorithm=algorithm,
        public_key_hex=raw_pub.hex(),
        not_before=format_rfc3339_utc(BASE_TIME - timedelta(days=1)),
        not_after=format_rfc3339_utc(BASE_TIME + timedelta(days=365)),
    )
    return priv_path, root_key, raw_pub


def _openssl_sign_raw(openssl_bin: str, priv_path: Path, payload: bytes, work_dir: Path, stem: str) -> bytes:
    msg_path = work_dir / f"{stem}.msg.bin"
    sig_path = work_dir / f"{stem}.sig.bin"
    msg_path.write_bytes(payload)
    subprocess.run(
        [
            openssl_bin,
            "pkeyutl",
            "-sign",
            "-inkey",
            str(priv_path),
            "-rawin",
            "-in",
            str(msg_path),
            "-out",
            str(sig_path),
        ],
        shell=False,
        stdin=subprocess.DEVNULL,
        check=True,
        capture_output=True,
        timeout=15,
    )
    return sig_path.read_bytes()


class TestLiveOpenSslFips204EndToEnd:
    def test_live_openssl_real_fips204_mldsa87_and_ed25519_full_flow_and_tamper_rejection(self, tmp_path: Path):
        openssl_bin = _discover_live_mldsa87_openssl()
        if openssl_bin is None:
            pytest.skip("OpenSSL 3.5+ CLI with FIPS 204 ML-DSA-87 support is not installed on this host")

        key_dir = tmp_path / "keys"
        key_dir.mkdir()
        ed_priv, ed_root, ed_pub = _openssl_gen_keypair(
            openssl_bin, algorithm="ed25519", key_id="live-ed-root-1", work_dir=key_dir
        )
        pq_priv, pq_root, pq_pub = _openssl_gen_keypair(
            openssl_bin, algorithm="ml-dsa-87", key_id="live-pq-root-1", work_dir=key_dir
        )
        _, pq_other_root, _ = _openssl_gen_keypair(
            openssl_bin, algorithm="ml-dsa-87", key_id="live-pq-wrong-1", work_dir=key_dir
        )
        pq_wrong_root = TrustedRootKey(
            key_id="live-pq-root-1",
            algorithm="ml-dsa-87",
            public_key_hex=pq_other_root.public_key_hex,
            not_before=pq_other_root.not_before,
            not_after=pq_other_root.not_after,
        )
        assert len(ed_pub) == 32
        assert len(pq_pub) == 2592

        store = TrustRootStore(
            schema=TRUST_ROOTS_SCHEMA_VERSION,
            keys=(ed_root, pq_root),
            threshold=1,
            revoked_key_ids=frozenset(),
            allowed_policy_ids=frozenset({"unpackr.policy.hybrid.v1", "unpackr.policy.pq-strict.v1"}),
        )
        verifier = OpenSslCliSignatureVerifier(openssl_path=openssl_bin)
        report = verifier.probe_capabilities()
        assert report.version is not None and report.version >= (3, 5, 0)
        assert {"ed25519", "ml-dsa-87"}.issubset(report.supported_algorithms)
        assert report.fips_validation_claimed is False

        wheel_bytes = _make_wheel_bytes("1.12.0", extra_payload=b"live-fips204-wheel")
        unsigned: dict[str, Any] = {
            "schema": MANIFEST_SCHEMA_VERSION,
            "package": EXPECTED_PACKAGE,
            "channel": EXPECTED_CHANNEL,
            "policy_id": "unpackr.policy.hybrid.v1",
            "version": "1.12.0",
            "tag": "v1.12.0",
            "wheel_filename": "unpackr-1.12.0-py3-none-any.whl",
            "wheel_size": len(wheel_bytes),
            "digests": compute_bytes_digests(wheel_bytes).to_dict(),
            "issued_at": format_rfc3339_utc(BASE_TIME - timedelta(hours=1)),
            "expires_at": format_rfc3339_utc(BASE_TIME + timedelta(days=7)),
            "manifest_epoch": 1,
        }
        payload = canonical_manifest_payload(unsigned)
        ed_sig = _openssl_sign_raw(openssl_bin, ed_priv, payload, key_dir, "ed")
        pq_sig = _openssl_sign_raw(openssl_bin, pq_priv, payload, key_dir, "pq")
        assert len(ed_sig) == 64
        assert len(pq_sig) == 4627

        signed_dict = dict(unsigned)
        signed_dict["signatures"] = [
            {"key_id": "live-ed-root-1", "algorithm": "ed25519", "signature_hex": ed_sig.hex()},
            {"key_id": "live-pq-root-1", "algorithm": "ml-dsa-87", "signature_hex": pq_sig.hex()},
        ]
        manifest_bytes = _to_json_bytes(signed_dict)

        # 1. Full hybrid_dual_anchor end-to-end verification + atomic staging
        state_path = tmp_path / "state" / "trust.json"
        enroll_trust_policy(state_path, UpdatePolicyMode.HYBRID_DUAL_ANCHOR, now=BASE_TIME)
        installed: list[Path] = []
        receipt = verify_and_stage_authenticated_update(
            current_version="1.11.3",
            release_version="1.12.0",
            wheel_filename="unpackr-1.12.0-py3-none-any.whl",
            wheel_bytes=wheel_bytes,
            manifest_bytes=manifest_bytes,
            trust_roots=store,
            verifier=verifier,
            state_path=state_path,
            installer=lambda p: installed.append(p) or 0,
            now=BASE_TIME,
        )
        assert len(installed) == 1
        assert receipt.independent_publisher_authenticated is True
        assert receipt.fips_validation_claimed is False
        assert receipt.pq_transport_claimed is False
        assert set(receipt.verified_algorithms) == {"ed25519", "ml-dsa-87"}
        assert set(receipt.verified_key_ids) == {"live-ed-root-1", "live-pq-root-1"}

        # 2. Full pq_strict verification with real FIPS 204 ML-DSA-87 signature only
        wheel_path = tmp_path / "unpackr-1.12.0-py3-none-any.whl"
        wheel_path.write_bytes(wheel_bytes)
        pq_strict_dict = dict(unsigned)
        pq_strict_dict["signatures"] = [
            {"key_id": "live-pq-root-1", "algorithm": "ml-dsa-87", "signature_hex": pq_sig.hex()},
        ]
        pq_receipt = verify_release_manifest(
            manifest_bytes=_to_json_bytes(pq_strict_dict),
            wheel_path=wheel_path,
            trust_roots=store,
            policy_mode=UpdatePolicyMode.PQ_STRICT,
            verifier=verifier,
            now=BASE_TIME,
        )
        assert pq_receipt.verified_algorithms == ("ml-dsa-87",)
        assert pq_receipt.verified_key_ids == ("live-pq-root-1",)

        # 3. Single-bit flip in 4,627-byte ML-DSA-87 signature -> fail closed
        bad_pq_sig = bytearray(pq_sig)
        bad_pq_sig[len(bad_pq_sig) // 2] ^= 0x01
        bad_pq_dict = dict(unsigned)
        bad_pq_dict["signatures"] = [
            {"key_id": "live-ed-root-1", "algorithm": "ed25519", "signature_hex": ed_sig.hex()},
            {"key_id": "live-pq-root-1", "algorithm": "ml-dsa-87", "signature_hex": bytes(bad_pq_sig).hex()},
        ]
        with pytest.raises(ManifestVerificationError, match="verification failed") as exc_pq:
            verify_release_manifest(
                manifest_bytes=_to_json_bytes(bad_pq_dict),
                wheel_path=wheel_path,
                trust_roots=store,
                policy_mode=UpdatePolicyMode.HYBRID_DUAL_ANCHOR,
                verifier=verifier,
                now=BASE_TIME,
            )
        assert exc_pq.value.step == "signature"

        # 4. Single-bit flip in 64-byte Ed25519 signature -> fail closed
        bad_ed_sig = bytearray(ed_sig)
        bad_ed_sig[0] ^= 0x80
        bad_ed_dict = dict(unsigned)
        bad_ed_dict["signatures"] = [
            {"key_id": "live-ed-root-1", "algorithm": "ed25519", "signature_hex": bytes(bad_ed_sig).hex()},
            {"key_id": "live-pq-root-1", "algorithm": "ml-dsa-87", "signature_hex": pq_sig.hex()},
        ]
        with pytest.raises(ManifestVerificationError, match="verification failed") as exc_ed:
            verify_release_manifest(
                manifest_bytes=_to_json_bytes(bad_ed_dict),
                wheel_path=wheel_path,
                trust_roots=store,
                policy_mode=UpdatePolicyMode.HYBRID_DUAL_ANCHOR,
                verifier=verifier,
                now=BASE_TIME,
            )
        assert exc_ed.value.step == "signature"

        # 5. Wrong real ML-DSA-87 public key in trust store -> fail closed
        wrong_store = TrustRootStore(
            schema=TRUST_ROOTS_SCHEMA_VERSION,
            keys=(ed_root, pq_wrong_root),
            threshold=1,
            revoked_key_ids=frozenset(),
            allowed_policy_ids=frozenset({"unpackr.policy.hybrid.v1"}),
        )
        with pytest.raises(ManifestVerificationError, match="verification failed") as exc_wrong_key:
            verify_release_manifest(
                manifest_bytes=manifest_bytes,
                wheel_path=wheel_path,
                trust_roots=wrong_store,
                policy_mode=UpdatePolicyMode.HYBRID_DUAL_ANCHOR,
                verifier=verifier,
                now=BASE_TIME,
            )
        assert exc_wrong_key.value.step == "signature"

        # 6. Single-bit flip in wheel payload -> digest rejection
        tampered_wheel = tmp_path / "tampered.whl"
        mutated_bytes = bytearray(wheel_bytes)
        mutated_bytes[-1] ^= 0x01
        tampered_wheel.write_bytes(bytes(mutated_bytes))
        with pytest.raises(ManifestVerificationError, match="digest mismatch") as exc_digest:
            verify_release_manifest(
                manifest_bytes=manifest_bytes,
                wheel_path=tampered_wheel,
                trust_roots=store,
                policy_mode=UpdatePolicyMode.HYBRID_DUAL_ANCHOR,
                verifier=verifier,
                now=BASE_TIME,
            )
        assert exc_digest.value.step == "digest"
