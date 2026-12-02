# Known limitations of the local Docker release

**Recommended use is one investigator on a trusted machine with the default Docker configuration.** The browser connects to `127.0.0.1:8100`, and PostgreSQL stays inside Docker. A previous `APP_BIND_ADDRESS` override, a reverse proxy, or port forwarding can still make the application reachable from other machines. Check those settings when upgrading. Shared LAN, internet-facing and multi-organization hosting remain experimental.

## Existing accounts and case files

| Installation or account | Access after upgrading |
| --- | --- |
| Installation owner, original single-organization database | All 26 shipped shards, including legacy investigation and installation maintenance. |
| Other accounts in that organization | Account functions and the Templates, Letters, Reports and Packets operations allowed by the account’s role. |
| Existing multi-organization database | The same four organization-scoped shards and account functions. Legacy investigation and maintenance are restricted for every account, including the installation owner. Creating another organization through the web interface is disabled. |

An upgrade preserves existing accounts and files. Older records with ambiguous ownership stay hidden. The ownership recovery script covers selected types of records. A canonical upload may require re-import from backup after its owner is verified. Re-import assigns a new document ID. Back up the database, complete document volume and private configuration together. Older root-owned volumes also need a one-time permission change before starting the new app. [Upgrade instructions](../STARTUP.md#upgrading-existing-docker-installations)

## Files, OCR and external services

The application container parses documents and images and has access to the case files. For evidence you suspect was deliberately crafted to compromise an analyst’s machine, use a disposable VM with a copy of the case data. The shipped Docker image includes English offline OCR with Tesseract. PaddleOCR requires an optional source installation. Automatic 7z extraction is disabled.

Using a cloud model or an external image service can send case material to that provider. Loading detailed online map tiles contacts the tile provider. Builds and optional model downloads also use the network. For sensitive cases, select local services and prepare any required models before disconnecting. [Offline deployment guide](airgap_deployment.md)

## What the maintainer tested

The December 1, 2026 review covered Linux amd64 Docker, including fresh setup, browser sign-in, offline OCR, a populated upgrade, a restore to empty volumes, and processing and exporting an uploaded document. It also tested the four shared shards with accounts from two organizations. ARM deployments, live external providers and shared reverse proxies fall outside that coverage.

The application image passed 380 selected Linux tests. The broader Python comparison recorded 1,921 passes, 260 failures, 179 errors and 12 skips after isolated reruns. All 439 failures and errors also occurred on the previous public revision. This leaves gaps in checks for older features.

The December 1 scans of the locally tested images found 18 Critical and 178 High package/advisory matches in the application and 6 Critical and 110 High matches in PostgreSQL. None had a vendor fix available for the installed release at scan time. These counts include multiple packages matching one advisory. Reachability depends on how the application uses the component. The `release-image-audit` artifact on each successful Docker Build run contains the inventories and advisory reports for the images tested by GitHub. [Docker Build runs](https://github.com/mantisfury/ArkhamMirror/actions/workflows/docker.yml)
