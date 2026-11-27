# Offline ext4 experiment evidence

See [the measured report](../../../docs/ext4-materialization-testing.md).
`summary.csv` and `summary.json` contain all 17 retained attempts: 13 successes
and four failed attempts/diagnoses. Expected negative tests are additionally
retained within `normal-1g-smoke`.

Command output and GNU time files are sanitized, bounded raw observations.
Small JSON inventories are complete. Files ending in `.summary.json` explicitly
identify abridged observations with original counts, canonical-array digests,
representative records, and original-file hashes. They are **not complete
precommit manifests or recovery inputs**. Complete sanitized inventories are
retained in the external experiment archive, not committed as enormous logs.

Retained complete archive SHA256:
`c73f7bf4a22ac8f5edea9619e55d8fa83d0fbcdbf07945c1d03874fd74dbc4de`.
`verification.json` records publication/invariant checks and cleanup outcomes;
`local-validation.txt` and `final-validation.txt` record local and real-device
CTest results. `ladder-source-sha256.txt` and `source-sha256.txt` distinguish the
large measured ladder from the final minor guard/reporting hardening.

Tool manifests were sanitized only after live tools completed. Source hashes,
versions, allocation units, command options, timings, actual metadata sectors,
sample digests, full-range GENERATED map checks, and shutdown outcomes remain
traceable. Legacy sample no-reads flags refer to the initial unwritten phase;
post-conversion read-sector counters describe a later observation.

These results do not establish production safety or transactional recovery.
