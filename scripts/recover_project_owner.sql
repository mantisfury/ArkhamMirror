\set ON_ERROR_STOP on
-- Run only after a backup and independent review of this project and its data.
BEGIN;
SET LOCAL search_path = pg_catalog;
SELECT set_config('arkham.recovery_id', :'record_id', true),
       set_config('arkham.recovery_tenant', :'tenant_id', true);

DO $recover$
DECLARE
    target text := current_setting('arkham.recovery_id');
    destination uuid := current_setting('arkham.recovery_tenant')::uuid;
BEGIN
    PERFORM 1 FROM arkham_auth.tenants WHERE id = destination AND is_active FOR SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Organization is missing or inactive';
    END IF;
    PERFORM 1 FROM arkham_frame.projects WHERE id = target AND tenant_id IS NULL FOR UPDATE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Project is missing or already assigned';
    END IF;
    IF EXISTS (SELECT 1 FROM arkham_frame.documents
               WHERE project_id = target AND tenant_id IS DISTINCT FROM destination) THEN
        RAISE EXCEPTION 'Verify and reconcile linked document ownership first';
    END IF;
    UPDATE arkham_frame.projects SET tenant_id = destination, selected = false WHERE id = target;
END
$recover$;
COMMIT;
