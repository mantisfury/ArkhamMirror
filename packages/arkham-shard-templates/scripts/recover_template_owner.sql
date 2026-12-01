\set ON_ERROR_STOP on
-- Run with psql -v template_id=... -v tenant_id=... -f recover_template_owner.sql.
BEGIN;
SET LOCAL search_path = pg_catalog, public;
SELECT set_config('arkham.recovery_template', :'template_id', true),
       set_config('arkham.recovery_tenant', :'tenant_id', true);

DO $recover$
DECLARE
    target_template text := current_setting('arkham.recovery_template');
    target_tenant uuid := current_setting('arkham.recovery_tenant')::uuid;
    previous_owner uuid;
BEGIN
    PERFORM 1 FROM arkham_auth.tenants WHERE id = target_tenant AND is_active FOR SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Destination tenant is missing or inactive';
    END IF;

    SELECT t.tenant_id INTO STRICT previous_owner
    FROM public.arkham_templates t WHERE t.id = target_template FOR UPDATE;
    IF previous_owner IS NOT NULL AND previous_owner <> target_tenant THEN
        RAISE EXCEPTION 'Template already belongs to another tenant';
    END IF;

    PERFORM 1 FROM public.arkham_template_versions WHERE template_id = target_template FOR UPDATE;
    IF EXISTS (
        SELECT 1 FROM public.arkham_template_versions
        WHERE template_id = target_template AND tenant_id <> target_tenant
    ) THEN
        RAISE EXCEPTION 'Version history has a conflicting owner; neither table was changed';
    END IF;

    UPDATE public.arkham_templates SET tenant_id = target_tenant
    WHERE id = target_template AND tenant_id IS NULL;
    UPDATE public.arkham_template_versions SET tenant_id = target_tenant
    WHERE template_id = target_template AND tenant_id IS NULL;
END
$recover$;
COMMIT;
