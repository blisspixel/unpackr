# Authenticated wheel updates

Status for issue #80 is a proposed policy. There is no change to the update command or its network behavior.

## Trust today

Only an explicit update command checks GitHub. The installer verifies the wheel against its selected SHA-256 sidecar or checksum list and the API digest when present. At least one source must verify. The wheel must have a single package metadata record and unambiguous name and version. The updater does not verify the published build attestations. A release account able to replace the wheel and checksums remains trusted.

## Proposed rollout

Use [The Update Framework](https://theupdateframework.io/docs/metadata/) through a maintained Python client. Start with an offline test repository. Require an independently authenticated initial root in the installer, with offline threshold root keys held separately from release uploads. Put target signing under separate approval from the GitHub publishing job. Exercise threshold rotation with old and new roots before enabling the policy. Treat loss of the local trust cache as a recovery event requiring authenticated rebootstrap.

1. Keep the existing checks in legacy mode. Require an explicit local enrollment for authenticated mode during migration. Persist that choice outside the downloads tree. Neither a release flag nor a network response may lower the policy.
2. Refresh signed metadata with expiration, version and threshold checks using the provider. Preserve its trusted versions across restarts. Reject stale or inconsistent snapshots. Keep the HTTPS host, redirect, deadline and byte limits for the provider fetcher.
3. Use the exact wheel filename as the signed target with length and SHA-256. Require signed custom fields for schema version 1, package, stable channel, release version and policy ID. Match the release, wheel metadata and local policy exactly. The trusted root and provider determine valid algorithms. Reject unknown schemas, missing policy IDs, or unsupported required suites. Introduce any stronger suite only after provider qualification and an authorized policy transition. No bespoke signature format.
4. Require a release newer than the installed version and at least as new as the highest authenticated accepted version. Pin that version to its target digest to permit a retry after installer failure. Serialize updates, durably replace the accepted state before installer invocation and stop on any state error. Keep verified metadata advancement separate from installation success. An installer failure may require environment repair.
5. Stage privately and retain current archive, identity and checksum checks. On failed verification remove temporary files and report the failed step. Never retry in legacy mode. Leave normal extraction offline.

## Qualification before shipping

Use synthetic wheels, test-only keys, a local fixture fetcher, a controlled clock and a recording installer. Run on all supported OS and Python combinations.

| Experiment | Expected result |
| --- | --- |
| Valid legacy update before enrollment, valid authenticated update after enrollment | Exactly one matching installer invocation per run |
| Check only, no newer version, or cancelled | No installation |
| Wrong key or target, missing or malformed signatures, missing threshold, expired timestamp | Refuse before installation |
| Unknown or removed policy ID, unsupported suite, missing metadata after enrollment | Refuse with no fallback |
| Older snapshot, older release, same version with changed bytes, interrupted state write | Refuse and preserve prior accepted state |
| Successful rotation, failed installer then identical retry | Verify again under current trust policy |

An offline Windows Python 3.15.3 probe reported OpenSSL 3.5.10 and TLS 1.3 support via Python's ssl module. This measures local capability only. Record the runtime provider and actual negotiated protocol and group where exposed on each supported platform in a separate controlled test. Report unavailable evidence as unknown. No post-quantum negotiation or independent publisher authentication is claimed today.
