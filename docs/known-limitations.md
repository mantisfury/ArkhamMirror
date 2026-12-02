# Known limitations of the local Docker release

**Only a single investigator using the [standard launcher](../STARTUP.md) on a trusted computer is supported.** Remote connections are unsafe and unsupported. The launcher requires Docker Engine 28 or newer. Only the browser relay publishes a port, on IPv4 loopback. Retire old proxies, tunnels and forwarding. [Network checks and outbound provider option](local-network.md)

Sign in again after upgrading. Existing passwords continue to work. New and changed passwords need at least 12 characters. Use **Change password** in the account menu to rotate yours. This requires the current password and ends all sign-ins for that account. New secondary accounts default to Viewer. Browser sign-ins expire after 15 minutes without user activity and one hour overall by default. Save your work before expiry. API clients must request a new sign-in on expiry. Passive polling does not renew it. API clients can signal deliberate user activity with `POST /api/auth/session/activity` until the absolute deadline.

## Existing accounts and case files

The table describes the default with project teams off. The owner of an eligible installation can permanently opt in to [project teams](project-teams.md). That pilot replaces the other accounts' organization-wide features with a limited project workspace and read-only viewers. Review all administrators and back up before enabling.

| Installation or account | Access after upgrading |
| --- | --- |
| Installation owner, original single-organization database | All 26 shipped shards, including legacy investigation and installation maintenance. |
| Other accounts in that organization | Account functions and the Templates, Letters, Reports and Packets operations allowed by the account’s role. |
| Existing multi-organization database | The same four organization-scoped shards and account functions. Legacy investigation and maintenance are restricted for every account, including the installation owner. Creating another organization through the web interface is disabled. |

An upgrade preserves existing accounts and files. Older records with ambiguous ownership stay hidden. The ownership recovery script covers selected types of records. A canonical upload may require re-import from backup after its owner is verified. Re-import assigns a new document ID. Back up the database, complete document volume and private configuration together. Older root-owned volumes also need a one-time permission change before starting the new app. [Upgrade instructions](../STARTUP.md#upgrading-existing-docker-installations)

## Files, OCR and external services

Docker uses a network-disconnected worker for file classification, extraction, OCR, supported image analysis and packet imports. It sees the submitted bytes and has a separate temporary directory for each job. It has no case-store volume or credentials. One operation runs at a time. Worker unavailability, excessive processing time or unsupported formats can cause a job to fail. Review the job and its output before relying on the result.

- Individual file processing has a 100 MiB input limit, a 32 MiB result limit and a 150-second deadline. Upload or workload limits can be lower. Unpack trusted archives separately before intake. Docker OCR uses bundled English Tesseract. Advanced image preprocessing, PaddleOCR and vision model OCR are unavailable. Large PDFs may need splitting.
- Packet import reads references and metadata from the organization's packet directory. Bundles are limited to 32 MiB, manifests to 4 MiB and imports to 5,000 references. Embedded files are never extracted.
- The worker process is replaced between jobs, but the container is reused. Browser previews, indexing, ordinary text processing and exports remain outside the worker. Treat suspected hostile evidence as unsafe. Use a disposable virtual machine with minimal copies and no secrets.
- The default app has no outbound gateway. It uses bundled maps. Cloud AI, external image services and a model server on the host require explicit outbound access and may receive case data. Building and downloading models also use the network. [Offline guide](airgap_deployment.md)

[Local security regression checks](local-security-checks.md) explain the internal checks and their limits.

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

## Local import and database dependencies

The [review of the draft images at `102a6b0`](https://github.com/mantisfury/ArkhamMirror/actions/runs/46862817825) started with 24 Critical package matches across 12 advisory IDs. Multiple packages can share the same affected source. Keep all scanner results visible and check the reports for the exact images before release. The controls below apply to new builds of this candidate.

| Component | What changes for local use |
| --- | --- |
| TIFF ([CVE-2026-52490](https://security-tracker.debian.org/tracker/CVE-2026-52490)) | The affected program is [tiffcrop](https://packages.debian.org/trixie/amd64/libtiff-tools/filelist). The image keeps the TIFF codec and excludes that utility. The worker check requires the codec, and the installed OCR test reads a compressed TIFF. A package match can remain for the codec. |
| XML ([CVE-2026-6653](https://security-tracker.debian.org/tracker/CVE-2026-6653)) | Open in the system libraries of both images. The worker's separate lxml parser must use libxml2 2.11 or later. OCR passes a freshly encoded raster to Tesseract. Its model loader still uses libarchive, which depends on system XML. PostgreSQL also uses system XML. A parser crash is possible if affected XML handling is used. |
| curl (eight advisories below) | Tesseract and Poppler receive local input only. Both are built without their optional curl clients. Hosted AI connections, when explicitly enabled, use separate application clients. The worker stays disconnected. |
| SQLite ([CVE-2025-7458](https://security-tracker.debian.org/tracker/CVE-2025-7458)) | The database image removes the unused GPG utilities and their SQLite library. Package signature verification and PostgreSQL encryption remain available. The app has a separate, newer SQLite. |
| GNU C Library ([CVE-2026-5450](https://security-tracker.debian.org/tracker/CVE-2026-5450)) | Open in the database image. Four Debian package matches share one source. The supported workflow does not ask PostgreSQL to perform the affected formatted input operation. Retain the current database platform and check text ordering after upgrade. A change of locale libraries can [invalidate existing indexes](https://www.postgresql.org/docs/15/sql-altercollation.html). |

The two former curl libraries were required by the packaged OCR and PDF tools. Each matched the same eight advisories. The first regular upstream releases with fixes are listed below.

- 8.21.0 — [CVE-2026-10536](https://curl.se/docs/CVE-2026-10536.html), [CVE-2026-11856](https://curl.se/docs/CVE-2026-11856.html), [CVE-2026-8926](https://curl.se/docs/CVE-2026-8926.html), [CVE-2026-9079](https://curl.se/docs/CVE-2026-9079.html)
- 8.22.0 — [CVE-2026-18924](https://curl.se/docs/CVE-2026-18924.html), [CVE-2026-19931](https://curl.se/docs/CVE-2026-19931.html)
- 8.23.0 — [CVE-2026-86414](https://curl.se/docs/CVE-2026-86414.html), [CVE-2026-92388](https://curl.se/docs/CVE-2026-92388.html)

Only the installed libraries in the final containers are covered by these dispositions. Build tools and older image layers can include additional files. Local builds take longer because they compile the two import tools from signed Debian repositories. The app image includes the source archives and build scripts in `/usr/share/doc/arkhammirror`. The custom packages carry a `+arkham1` suffix. Rebuild the image to update them. The main release workflow refreshes native package stages. Check the inventories, library versions and installed import tests whenever these packages change.

### Limits on PDF signature verification

The Poppler builder downloads [pinned upstream test files](https://gitlab.freedesktop.org/poppler/test/-/tree/91ee031c882634c36f2f0f2f14eb6646dd542fb9) during the build and runs the suite offline. The test files and the reference binary stay out of the final image. Building from source requires access to Debian and the upstream test repository.

One OpenPGP sample returned an empty signer name with both Debian's standard library and the local build. Debian's package recipe normally ignores upstream test failures. This build requires the other suites to pass. It accepts that one failure only if the same-version Debian library produces the same test results. The check leaves the sample and signature validation unchanged. An empty signer field is inconclusive. Verify signatures independently before relying on them as evidence.

Keep the default offline mode, use trusted OCR models, and back up both the database and the file volume. The separate worker reduces the consequences of parser failures. Imported files can still interrupt processing. These checks cover specific advisories and ordinary workflows. Remote access and shared production hosting remain unsupported. The optional project teams workspace is a local pilot.

## Prior candidate checks

On December 2, 2026, the Linux amd64 image built locally from `caa9e3d` passed 2,857 tests across 27 packages with no failures, errors or skips. Additional checks covered the browser project picker, upload and search, the same case with a cached MiniLM model, recovery of a scanned PDF from 2.2.0, an older backup restore and the shared document workflows. Testing used synthetic data. Live LLM responses, GPU OCR and large case collections remain outside this coverage.

## Earlier release review

The December 1, 2026 review covered Linux amd64 Docker, including fresh setup, browser sign-in, offline OCR, a populated upgrade, a restore to empty volumes, and processing and exporting an uploaded document. It also tested the four shared shards with accounts from two organizations. ARM deployments, live external providers and shared reverse proxies fall outside that coverage.

Before the casework repairs, the application image passed 380 selected Linux tests. The broader Python comparison recorded 1,921 passes, 260 failures, 179 errors and 12 skips after isolated reruns. All 439 failures and errors also occurred on the previous public revision. These are historical results from the earlier test setup.

The December 1 scans of the locally tested images found 18 Critical and 178 High package/advisory matches in the application and 6 Critical and 110 High matches in PostgreSQL. None had a vendor fix available for the installed release at scan time. These counts include multiple packages matching one advisory. Reachability depends on how the application uses the component. The `release-image-audit` artifact on each successful Docker Build run contains the inventories and advisory reports for the images tested by GitHub. [Docker Build runs](https://github.com/mantisfury/ArkhamMirror/actions/workflows/docker.yml)
