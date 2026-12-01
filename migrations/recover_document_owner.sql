\set ON_ERROR_STOP on
\if :{?reviewed_missing_letter_template}
\else
\set reviewed_missing_letter_template false
\endif
-- Explicit operator recovery for ONE independently verified document or packet.
BEGIN;
SET LOCAL search_path = pg_catalog, public;
SELECT set_config('arkham.recovery_kind', :'kind', true),
       set_config('arkham.recovery_id', :'record_id', true),
       set_config('arkham.recovery_tenant', :'tenant_id', true),
       set_config('arkham.reviewed_missing_letter_template', :'reviewed_missing_letter_template', true);

DO $recover$
DECLARE
    kind text := current_setting('arkham.recovery_kind');
    target text := current_setting('arkham.recovery_id');
    owner_id uuid := current_setting('arkham.recovery_tenant')::uuid;
    relation text;
    child text;
    old_owner uuid;
    linked_template text;
    conflict boolean;
    matched integer;
BEGIN
    relation := CASE kind
        WHEN 'letter' THEN 'arkham_letters'
        WHEN 'letter_template' THEN 'arkham_letter_templates'
        WHEN 'report' THEN 'arkham_reports'
        WHEN 'report_template' THEN 'arkham_report_templates'
        WHEN 'report_schedule' THEN 'arkham_report_schedules'
        WHEN 'packet' THEN 'arkham_packets'
    END;
    IF relation IS NULL THEN
        RAISE EXCEPTION 'Unknown record kind';
    END IF;
    PERFORM 1 FROM arkham_auth.tenants WHERE id = owner_id AND is_active FOR SHARE;
    IF NOT FOUND THEN
        RAISE EXCEPTION 'Destination organization is missing or inactive';
    END IF;
    EXECUTE format('SELECT tenant_id FROM public.%I WHERE id = $1 FOR UPDATE', relation)
        INTO STRICT old_owner USING target;
    IF old_owner IS NOT NULL AND old_owner <> owner_id THEN
        RAISE EXCEPTION 'Record already belongs to another organization';
    END IF;

    IF kind IN ('letter', 'report_schedule') THEN
        EXECUTE format('SELECT template_id FROM public.%I WHERE id = $1', relation)
            INTO linked_template USING target;
        IF linked_template IS NOT NULL THEN
            EXECUTE format('SELECT tenant_id FROM public.%I WHERE id = $1 FOR SHARE',
                CASE kind WHEN 'letter' THEN 'arkham_letter_templates' ELSE 'arkham_report_templates' END)
                INTO old_owner USING linked_template;
            GET DIAGNOSTICS matched = ROW_COUNT;
            IF old_owner IS DISTINCT FROM owner_id AND NOT (
                kind = 'letter' AND matched = 0 AND current_setting('arkham.reviewed_missing_letter_template')::boolean
            ) THEN
                RAISE EXCEPTION 'Verify and recover the linked template first';
            END IF;
        END IF;
    END IF;
    IF kind = 'packet' THEN
        FOREACH child IN ARRAY ARRAY['arkham_packet_contents', 'arkham_packet_shares', 'arkham_packet_versions'] LOOP
            EXECUTE format('SELECT id FROM public.%I WHERE packet_id = $1 FOR UPDATE', child) USING target;
            EXECUTE format('SELECT EXISTS(SELECT 1 FROM public.%I WHERE packet_id = $1 AND tenant_id <> $2)', child)
                INTO conflict USING target, owner_id;
            IF conflict THEN
                RAISE EXCEPTION 'Packet has a child record belonging to another organization';
            END IF;
            EXECUTE format('UPDATE public.%I SET tenant_id = $2 WHERE packet_id = $1 AND tenant_id IS NULL', child)
                USING target, owner_id;
        END LOOP;
    END IF;
    EXECUTE format('UPDATE public.%I SET tenant_id = $2 WHERE id = $1 AND tenant_id IS NULL', relation)
        USING target, owner_id;
    IF kind = 'letter' THEN
        -- Recovery of a held letter includes an operator's review of its body and source.
        UPDATE public.arkham_letters SET content_reviewed = TRUE WHERE id = target AND tenant_id = owner_id;
    END IF;
END
$recover$;
COMMIT;
