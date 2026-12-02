# Local security checks

This table connects the 13 topics in an earlier review of revision `369325d` to the controls and regression checks in this candidate. It is a maintenance record. The independent reviewer has not marked those findings resolved. An account restriction can reduce exposure without making a feature suitable for use by other accounts.

| Review topic | Intended control | Regression evidence |
| --- | --- | --- |
| Installation reset | Require the owner and preserve installation and account records. | Frame `test_operator_maintenance.py` |
| AI provider credentials and case text | No provider environment or outbound route in the default stack. Bind keys to approved destinations when explicitly enabled. | `scripts/test_local.py`, Frame `test_provider_security.py` |
| Media and OCR file paths | Check evidence ownership. Send only selected bytes to the worker. | Media `test_security_evidence_paths.py`, OCR `test_evidence_access.py`, `ocr_smoke.py` and `file_worker_smoke.py` |
| Simultaneous setup | Require a local one-time token and one durable owner claim. | Frame `test_release_access.py` |
| Hypothesis matrices | Restrict legacy analysis to the owner. Scope supported report sources by organization. | `document_smoke.py` |
| Upload size | Limit request and file sizes, including streamed input. Bound worker input and results. | Frame `test_request_limits.py` and `test_file_worker.py`, Ingest `test_security_file_limits.py` |
| Project and document ownership | Filter by verified ownership. Keep ambiguous records private. Confirm upload destination. | Frame `test_release_access.py`, `test_browser_cases.py`, `test_original_ownership.py`, `test_document_scans.py`, Search `test_casework_pipeline.py` and `upgrade_casework.sh` |
| Background jobs | Restrict the legacy queue and maintenance controls to the owner. | Frame `test_operator_maintenance.py` covers job inputs, results and cancellation. See also `document_smoke.py`. |
| Original images | Tie access to the original owned evidence and disable caching. | Media `test_security_evidence_paths.py` |
| Login and upload limits | Use shared PostgreSQL counters and cap concurrent uploads. | Frame `test_request_limits.py` and `document_smoke.py` |
| Inactive organizations | Require a live, active organization and account, including for administrators. | Frame `test_release_access.py` |
| Internal events and history | Restrict shared event endpoints to the owner. | `document_smoke.py` |
| Image search credentials | Use fixed destinations and credential headers. Disable redirects. | Media `test_provider_privacy.py` with simulated providers |

The separate template report is covered by the Templates, Reports and Letters suites and `template_smoke.py`. The packaged browser, login sessions, network configuration and worker receive additional checks on an installed stack.

## What changes for existing cases

New uploads and originals go into folders for the verified organization. Older files stay in place. To open an original, storage checks the organization's current document record and the exact file reference. Anomalies and Provenance require this verified original. They cannot open a file using a path saved in document metadata alone. Keep a backup of both the file volume and the database.

Search excludes vectors that cannot be tied to the current organization's document and text chunk. Older case-specific indexes also require a matching owned project. If an older document stops appearing in semantic search, verify ownership first, then rebuild its embeddings. Do not relabel ambiguous data to make it visible.

The Dashboard queue remains shared internally. Only the installation owner can view job data and cancel work on a supported single-organization installation. These restrictions do not establish separate queues for team members.

## Optional local project teams

Upgrading does not activate sharing. The [team pilot](project-teams.md) has separate server-side grants for each project. The team suites, `team_smoke.py` and `browser/team.cjs` exercise activation, permitted and refused operations, password changes, idle lock, revocation, restart and backup restoration. The legacy queue and original file tools remain owner-only. No team test certifies access from another computer.

## Interpreting the results

Package tests live under `packages/*/tests`. The Docker checks live under `.github/tests`. Backend unit tests also exercise decoders directly. Installed workflow checks require the real worker and verify that operations fail when it is missing. GitHub tests an upgrade from 2.2.0 and a separate backup restore using synthetic data. Consult the release check for the specific revision.

A passing check provides evidence only for the exercised configuration. Package advisories remain relevant even when a vendor fix is unavailable. Network isolation, account restrictions and a separate worker reduce exposure. They cannot guarantee that every file is safe. No hosted or remote deployment is supported.
