# Project teams

Project teams let people with separate sign-ins work on the same Docker installation. This is an opt-in pilot for a trusted group in the original organization. It does not make the app reachable from another computer. Keep the default local Docker binding. We do not recommend internet-facing, multi-organization or shared production hosting.

## Before enabling

**Activation is permanent in the app.** Back up the database, document volume and private configuration together. Practice restoring that backup on an isolated machine. Reverting to a pre-team version would discard the new access rules. Keep that installation private and review all accounts before restoring access. Restoring an earlier backup also loses later work.

Review every administrator and every active project first. Administrators see all active organization projects, including future ones. Team access applies to the entire project, including documents added or moved into it later. The owner retains access to all local tools and files. Do not grant administrator status to people who should see only selected projects.

Upgrading alone leaves existing roles and assignments unchanged. Without activation, the four organization-wide features still use the existing [account rules](known-limitations.md). After activation, non-owner users must sign in again. Their organization-wide Templates, Letters, Reports and Packets become inaccessible to them. The records remain available to the owner. Old project membership labels confer no rights. Multiple organizations, unverified project ownership and inactive projects are outside the team workspace.

## Who can do what

| Account | Project access | Allowed actions |
| --- | --- | --- |
| Administrator | All active projects in the organization | Read, search, upload text, write notes, assign projects to analysts, assign a viewer to one analyst, revoke access. |
| Analyst | Only administrator-assigned projects | Read, search, upload text, write notes, share selected assigned projects with their own supervised viewers. |
| Viewer (field agent) | Only projects that their supervisor delegates | Read and search the available document text and read notes. No uploads, notes, editing, deletion or sharing. |

The installation owner is an administrator with additional responsibilities. Only the owner can enable teams, manage accounts, create and archive projects, import other document formats or use the full investigation tools. Other administrators use the same limited casework tools as analysts. Anyone can change their own password in the team workspace.

## Start a team

1. As the owner, use **Projects** to create cases and check their documents. Create personal accounts in **Settings → Users**. New accounts default to Viewer. Give each person a different password.
2. Open **Project teams** in the top bar, review the warning, enter your current owner password, check the confirmation box and select **Enable project teams**.
3. As an administrator, open **Manage access**. Select an analyst. Use **Assign project** and **Assign viewer**. A viewer gains no access until the analyst shares a project.
4. As that analyst, open **Manage access**, choose a supervised viewer and one assigned project, then select **Delegate project**. Repeat for any additional cases.
5. As the viewer, open **Casework** and select a project. On a shared computer use separate operating system accounts and browser profiles. Tabs in the same profile share the signed-in account.

For example, an analyst assigned North and South can give a viewer access to North only. Another analyst can collaborate in North when an administrator assigns them the same project. The viewer has no access to South.

## Removing access

Use **Manage access → Revoke**. Removing an analyst from a project removes every delegation the analyst made for that project. Removing a viewer's supervisor removes all that viewer's delegations. Remove the old supervisor before assigning a new one. Deactivation, a role change or archiving a case also removes the affected grants. Reinstating the account or project requires new grants. Promoting someone to administrator gives them access to every active project.

The server checks access on each request and again before accepting a team write. Work already accepted can finish. Visible team pages check for changes about every 20 seconds and when returning to a hidden tab. Revocation cannot undo what someone has already seen, copied or saved. Changing a password or role, or deactivating an account, invalidates that account's existing sign-ins. Signing out revokes the current session on the server. The normal 15-minute inactivity lock and default one-hour expiry still apply. Password changes require the current password and a new password of at least 12 characters.

## Limits of the pilot

- Team uploads accept one UTF-8 text or Markdown file up to 5 MiB. They use local processing and skip automatic AI enrichment. Repeated submissions create separate documents. Ask the owner to handle other formats and indexing failures.
- The reader shows up to 200,000 characters per page. Search matches a contiguous phrase without regard to case, once per indexed page, including beyond the display limit. Missing text, failed indexing and OCR errors can leave gaps. Team accounts cannot fetch original files or use AI, exports or global search.
- Project and document notes are visible to everyone with access to the project. Only authors can edit their notes while they have write access. Conflicting edits require a reload. A linked note is hidden if the document leaves that project. Deleting the linked document or project also deletes the note. There is no separate note deletion or version history.
- The administrator API at `GET /api/team/audit` shows the latest 100 team actions, including explicit grants, revocations, uploads and note changes. It is not a full access history or an immutable evidence log.
- People and tabs connecting from the same address share request limits. Rapid activity or many open workspaces can cause temporary refusals (HTTP 429). Wait a minute and check access again.
- These controls cover application accounts. Anyone who controls the Docker host, volumes, database or backups can still access the underlying data. The installation owner controls the broader analysis features and any configured external services.

## Recovery

The release checks exercise a new installation, existing accounts on a 2.2.0 upgrade, and a restore of team permissions, revoked access, notes and original files. Tests use synthetic records. They do not establish capacity, security on a shared host or support for remote connections.

Before reopening a restored installation, keep the host private. Rotate the application signing key to invalidate restored sessions. Check restored account passwords, active status, administrators and all assignments against your current access records. A backup may predate a password change or revocation. Keep the database password consistent with the restored instance. Never downgrade an activated installation to a version that cannot enforce its team rules.
