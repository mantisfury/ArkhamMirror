# Upgrading Reports, Letters and report attachments

Reports and Letters remain enabled. Upgrade Frame, Templates, Reports, Letters and Packets together to 0.1.2 or later and use the matching Shell. The Compose image ships them together. Before upgrading an existing installation, back up PostgreSQL and any exported files that you need to retain.

## Access after upgrading

Sign in with your existing account. Viewers can list and read their organization's records and download existing exports. Analysts and administrators can also change documents, apply templates and generate exports. API clients must send their user's bearer token on each request, including downloads. The Docker default publishes the app on the host's loopback interface. A deployment serving other computers needs an explicitly configured network entry point.

Reports read data from tenant-filtered database queries. A source record without a matching organization cannot be included. Summary counts can show **Unavailable** for a missing source. Custom report definitions that fetch arbitrary endpoints need to be replaced with a supported source. Report generation happens during the request. Templates and schedules can be saved. Automatic scheduled report generation and delivery are unimplemented.

Letters treat user-entered text, including template values, as document text during export. Literal HTML in a letter appears as text. A letter has a 100,000-character text budget. PDF and DOCX exports also have a 2,000-line limit. Older oversized letters remain readable and can be shortened. The latest letter export and new completed report exports are stored in PostgreSQL. Download links check the signed-in user's organization every time.

Packet report attachments carry a verified report ID, title, type, format and status. Other packet content kinds export their references. An imported bundle containing a report reference is resolved again for the importing organization. Path-based packet import accepts JSON and ZIP files staged directly in the organization's packet directory, under the system temporary directory at `arkham_packets/<tenant UUID>/`. Export returns the path of the new bundle.

## Existing documents

Older versions could save an ordinary letter without an organization ID even when its author was signed in. An existing account can therefore see an empty list after upgrading. Check the unassigned records before concluding that documents were lost.

| Before the upgrade | What to expect |
| --- | --- |
| Owned report with an old file export | Its record remains visible. Generate a new report to obtain content. Older exports could include sources from other organizations. |
| Owned letter entered directly | The letter remains available. Export it again to create a downloadable copy. |
| Older letter linked to a native template or marked as derived from a native or shared template | The letter is held for operator review. Check its body, recipient and original template before releasing it to the owner. |
| Document, template, schedule or packet without an organization | It is retained in PostgreSQL and hidden until an operator verifies ownership. |
| File already downloaded or copied outside the app | That copy remains in its existing location. Review access to the file separately. |

## Recovering an individual record

Connect `psql` to the application's database using an operator account. Inspect candidate rows and independently confirm the owning organization. A local operator can start with these read-only queries.

```sql
SELECT id, name, slug FROM arkham_auth.tenants WHERE is_active;
SELECT id, title, tenant_id, template_id, content_reviewed
FROM public.arkham_letters WHERE tenant_id IS NULL OR content_reviewed IS NOT TRUE;
SELECT id, title FROM public.arkham_reports WHERE tenant_id IS NULL;
SELECT id, name FROM public.arkham_letter_templates WHERE tenant_id IS NULL;
SELECT id, name FROM public.arkham_report_templates WHERE tenant_id IS NULL;
SELECT id, template_id FROM public.arkham_report_schedules WHERE tenant_id IS NULL;
SELECT id, name FROM public.arkham_packets WHERE tenant_id IS NULL;
```

Use the recovery script below from the repository root after verifying one record. Substitute its actual kind, record ID and destination tenant UUID. Valid kinds are `letter`, `letter_template`, `report`, `report_template`, `report_schedule` and `packet`. For a held letter, inspect its stored body, metadata, recipient and source before running the script. Running it for a letter explicitly approves the text for that organization, including when the letter already has the correct owner.

```sh
psql -v kind=letter -v record_id=RECORD_ID -v tenant_id=TENANT_UUID -f scripts/recover_document_owner.sql
```

Recover a linked local template before its letter or report schedule. The script stops on conflicting ownership or an unresolved local template. For a packet it checks its constituent rows and assigns its unowned contents, shares and versions in the same transaction. Repeating an assignment to the verified owner is safe. A recovered report still requires a newly generated export. Shared Templates and their revisions have a [separate recovery procedure](../packages/arkham-shard-templates/README.md#recover-templates-after-upgrading).

If a letter's original local template was deleted, independently verify the letter and its complete text from another authoritative record. Add `-v reviewed_missing_letter_template=true` for that letter. This preserves the historical template ID. A template that exists with an unknown or conflicting owner still blocks recovery.

## Projects created before organization ownership was recorded

The Projects page, upload pipeline and project selector now share
`arkham_frame.projects`. A project without a verified organization stays in
the database and does not appear in the app. The upgrade does not infer
ownership from names, the active login or the number of organizations.
Legacy records in separate `public.arkham_projects` and related shard tables,
if present, remain untouched. Those tables are no longer the source for the
Projects page.

Back up the database and stop the application and workers. With an operator
account connected to that database, identify any unassigned Frame projects.

```sql
SELECT id, name FROM arkham_frame.projects WHERE tenant_id IS NULL;
SELECT id, name FROM arkham_auth.tenants WHERE is_active;
```

Independently verify the organization for each project and its associated
casework, including documents and vector collections. If ownership is unclear,
leave the records unassigned. To recover one reviewed Frame project, run
this command from the repository root with the database connection parameters
you normally use for psql.

```sh
psql -v record_id=PROJECT_ID -v tenant_id=TENANT_UUID -f scripts/recover_project_owner.sql
```

This operation assigns one Frame project. It refuses an existing assignment,
an inactive or missing organization, a conflicting project name, or linked
documents with missing or different ownership. It never reassigns documents.
If a project exists only in the old shard tables, create a new project in the
app and attach only the documents you have independently verified.

After restarting, check the Projects page and explicitly select the case.
The selection is shared across sessions within the organization. New uploads
capture that selection at intake. Clearing it leaves future uploads unassigned.
Existing documents keep their assignments. Projects organize casework within
the local workspace. They do not restrict access between people.
