# Known limitations of the local Docker release

**Recommended use is one investigator on a trusted machine with the default Docker configuration.** The browser connects to `127.0.0.1:8100`, and PostgreSQL stays inside Docker. A previous `APP_BIND_ADDRESS` override, a reverse proxy, or port forwarding can still make the application reachable from other machines. Check those settings when upgrading. Shared LAN, internet-facing and multi-organization hosting remain experimental.

## Existing accounts and case files

The table describes the default with project teams off. The owner of an eligible installation can permanently opt in to [project teams](project-teams.md). That pilot replaces the other accounts' organization-wide features with a limited project workspace and read-only viewers. Review all administrators and back up before enabling.

| Installation or account | Access after upgrading |
| --- | --- |
| Installation owner, original single-organization database | All 26 shipped shards, including legacy investigation and installation maintenance. |
| Other accounts in that organization | Account functions and the Templates, Letters, Reports and Packets operations allowed by the account’s role. |
| Existing multi-organization database | The same four organization-scoped shards and account functions. Legacy investigation and maintenance are restricted for every account, including the installation owner. Creating another organization through the web interface is disabled. |

An upgrade preserves existing accounts and files. Older records with ambiguous ownership stay hidden. The ownership recovery script covers selected types of records. A canonical upload may require re-import from backup after its owner is verified. Re-import assigns a new document ID. Back up the database, complete document volume and private configuration together. Older root-owned volumes also need a one-time permission change before starting the new app. [Upgrade instructions](../STARTUP.md#upgrading-existing-docker-installations)

## Files, OCR and external services

The application container parses documents and images and has access to the case files. For evidence you suspect was deliberately crafted to compromise an analyst’s machine, use a disposable VM with a copy of the case data. The shipped Docker image includes English offline OCR with Tesseract. PaddleOCR requires an optional source installation. Automatic 7z extraction is disabled.

Using a cloud model or an external image service can send case material to that provider. Loading detailed online map tiles contacts the tile provider. Builds and optional model downloads also use the network. For sensitive cases, select local services and prepare any required models before disconnecting. [Offline deployment guide](airgap_deployment.md)

## Working with cases after the casework update

- Each browser tab keeps its own case through page reloads and server restarts. A new tab starts with the last case selected for that account in the browser profile or the installation's default. API clients without a case header keep the existing shared default. Case selection does not restrict account access. Check the destination shown on the upload form. If you change cases after selecting files, confirm the new destination or switch back. Ask AI searches the selected case. Switch the header to Global to choose a different case in the chat panel. Older projects with no recorded owner stay hidden. [Review the recovery procedure](document-security-upgrade.md) before assigning a project. Records in older shard tables may need to be recreated.
- Check the document status, page count and text against the original. Automatic PDF OCR runs only on pages without extracted text. A page with a text header and an image of the body can still require manual OCR. Automatic PDF OCR supports up to 100 scanned pages and has a time limit. An unreadable page, including a truly blank one, flags the job for review. Existing scans are not reprocessed during upgrade. Run document OCR on those you need to recover.
- If the file or OCR text was saved but indexing failed, use Retry indexing in Documents after restoring the Parse shard. Older passages keep their original positions until reindexed. Passage sizes are measured in characters. Model token limits still apply. Repeating a parse refreshes derived text and mentions. Timeline entries from older versions or changed text can remain alongside new entries. Check for duplicates. Unowned analysis records stay hidden.
- Keyword search works without a model. Search warns when the selected collection includes documents with failed, unfinished or missing indexes. Review these documents before treating zero matches as evidence. Hybrid search reports when it falls back to keywords. Vector search requires compatible embeddings. Rebuild older indexes if the model changed. Search performance on large collections has not been measured. API clients should send regular expressions to `POST /api/search/regex`.
- Check extracted dates, claims and summaries against the original. A project summary uses up to ten documents. Graph and the curated entity list use different records. Provenance verification checks record links and cannot establish a file's authenticity.
- Rapid navigation or multiple clients can exhaust the request limit. If the app reports HTTP 429, wait one minute and retry.
- Settings backups contain portable preferences only. Keep separate backups of the database, file volume and private configuration. Some schedules and notification transports require optional dependencies.

## Release checks

The required **Release checks** job runs each backend package against disposable PostgreSQL databases. A failure, collection error or skipped test stops the build. Before manual reprocessing, the installed app must find all six test documents and their dates. It must flag an unreadable image and recover a failed indexing job across restart. The 2.2.0 upgrade test uses a browser to find and repair an older scan. An additional test checks backup restoration.

Model downloads are disabled during casework checks. Some integrations use test substitutes. Browser checks of the Ask AI project picker do not send questions to an LLM. A clean test run cannot establish the accuracy or completeness of OCR, searches, dates or AI output.

### Publishing images

A pull request runs the checks. Merging to main runs them again. Neither action updates the container registry. The successful main run keeps the tested image pair for three days.

1. Review the main run summary and both reports in its `release-image-audit` artifact. The job blocks Critical and High matches with vendor fixes. Other findings still need review.
2. Create a new stable Git tag on that exact commit, such as `v2.3.0`. Never reuse a version. Run **Publish reviewed Docker images** on main with the tag and the reviewed run ID and attempt from the summary. Leave the approval box clear for a dry run.
3. To publish, repeat with the approval box checked. The workflow loads the tested images, checks their identities, publishes both versioned tags and verifies the registry digests. It moves `latest` and `latest-postgres` last. Record both digests in the release notes.
4. Registry writes happen separately. If interrupted, check both tags and retry using the same run. If the images expire before publication, rerun **Docker Build** on main and review the new reports. If main has advanced, start a new release from the current tested commit.

## Prior candidate checks

On December 2, 2026, the Linux amd64 image built locally from `caa9e3d` passed 2,857 tests across 27 packages with no failures, errors or skips. Additional checks covered the browser project picker, upload and search, the same case with a cached MiniLM model, recovery of a scanned PDF from 2.2.0, an older backup restore and the shared document workflows. Testing used synthetic data. Live LLM responses, GPU OCR and large case collections remain outside this coverage.

## Earlier release review

The December 1, 2026 review covered Linux amd64 Docker, including fresh setup, browser sign-in, offline OCR, a populated upgrade, a restore to empty volumes, and processing and exporting an uploaded document. It also tested the four shared shards with accounts from two organizations. ARM deployments, live external providers and shared reverse proxies fall outside that coverage.

Before the casework repairs, the application image passed 380 selected Linux tests. The broader Python comparison recorded 1,921 passes, 260 failures, 179 errors and 12 skips after isolated reruns. All 439 failures and errors also occurred on the previous public revision. These are historical results from the earlier test setup.

The December 1 scans of the locally tested images found 18 Critical and 178 High package/advisory matches in the application and 6 Critical and 110 High matches in PostgreSQL. None had a vendor fix available for the installed release at scan time. These counts include multiple packages matching one advisory. Reachability depends on how the application uses the component. The `release-image-audit` artifact on each successful Docker Build run contains the inventories and advisory reports for the images tested by GitHub. [Docker Build runs](https://github.com/mantisfury/ArkhamMirror/actions/workflows/docker.yml)
