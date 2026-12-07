-- One-time cold-archive cleanup. First create and independently restore a
-- pg_dump custom archive of these seven tables outside Neon. Run this SQL only
-- after archive hash, restored row counts/content hashes, and V2 mappings pass.
-- The transaction is repeatable after success. RESTRICT is intentional.
BEGIN;
DO $$
DECLARE
    legacy text[] := ARRAY[
        'candidate_company_contacts','candidate_hotel_contacts',
        'candidate_company_provenance','candidate_hotel_provenance',
        'candidate_company_screening','candidate_companies','candidate_hotels'
    ];
    present integer;
BEGIN
    SELECT count(*) INTO present
    FROM unnest(legacy) AS name
    WHERE to_regclass('public.' || name) IS NOT NULL;
    IF present = 0 THEN RETURN; END IF;
    IF present <> cardinality(legacy) THEN
        RAISE EXCEPTION 'Partial legacy table set (% of %); stop for recovery review',present,cardinality(legacy);
    END IF;

    IF EXISTS (
        SELECT 1 FROM public.candidate_companies l
        LEFT JOIN outreach_v2.candidates v ON v.id=l.candidate_id
        WHERE v.id IS NULL OR v.kind <> 'company'
           OR v.name IS DISTINCT FROM l.company_name
           OR v.website IS DISTINCT FROM l.website
           OR v.industry IS DISTINCT FROM l.industry
           OR v.location IS DISTINCT FROM l.location
    ) OR EXISTS (
        SELECT 1 FROM public.candidate_hotels l
        LEFT JOIN outreach_v2.candidates v ON v.id=l.candidate_id
        WHERE v.id IS NULL OR v.kind <> 'hotel'
           OR v.name IS DISTINCT FROM l.company_name
           OR v.website IS DISTINCT FROM l.website
           OR v.industry IS DISTINCT FROM l.industry
           OR v.location IS DISTINCT FROM l.location
    ) THEN
        RAISE EXCEPTION 'A legacy candidate does not map exactly to V2; aborting cleanup';
    END IF;

    IF EXISTS (
        SELECT 1 FROM (
            SELECT candidate_id,email,source_url,evidence,purpose FROM public.candidate_company_contacts
            UNION ALL
            SELECT candidate_id,email,source_url,evidence,purpose FROM public.candidate_hotel_contacts
        ) l
        WHERE l.email IS NOT NULL AND NOT EXISTS (
            SELECT 1 FROM outreach_v2.contacts v
            WHERE v.candidate_id=l.candidate_id
              AND lower(btrim(v.email))=lower(btrim(l.email))
              AND v.source_url IS NOT DISTINCT FROM l.source_url
              AND v.purpose IS NOT DISTINCT FROM l.purpose
        )
    ) THEN RAISE EXCEPTION 'Legacy candidate/email/source/purpose mapping is incomplete; aborting cleanup'; END IF;

    RAISE NOTICE 'Legacy contact records with an exact V2 identity/source/purpose but differing evidence text: %; retaining exact raw evidence in the verified external archive',
        (SELECT count(*) FROM (
            SELECT DISTINCT candidate_id,lower(btrim(email)) email,source_url,evidence,purpose
            FROM public.candidate_company_contacts WHERE email IS NOT NULL
            UNION
            SELECT DISTINCT candidate_id,lower(btrim(email)),source_url,evidence,purpose
            FROM public.candidate_hotel_contacts WHERE email IS NOT NULL
        ) l WHERE NOT EXISTS (
            SELECT 1 FROM outreach_v2.contacts v
            WHERE v.candidate_id=l.candidate_id
              AND lower(btrim(v.email))=l.email
              AND v.source_url IS NOT DISTINCT FROM l.source_url
              AND v.evidence IS NOT DISTINCT FROM l.evidence
              AND v.purpose IS NOT DISTINCT FROM l.purpose
        ));

    IF EXISTS (
        SELECT 1 FROM (
            SELECT candidate_id FROM public.candidate_company_provenance
            UNION ALL SELECT candidate_id FROM public.candidate_hotel_provenance
            UNION ALL SELECT candidate_id FROM public.candidate_company_screening
            UNION ALL SELECT candidate_id FROM public.candidate_company_contacts
            UNION ALL SELECT candidate_id FROM public.candidate_hotel_contacts
        ) l LEFT JOIN outreach_v2.candidates v ON v.id=l.candidate_id WHERE v.id IS NULL
    ) THEN RAISE EXCEPTION 'Legacy provenance/screening/contact candidate mapping is incomplete'; END IF;

    IF EXISTS (
        SELECT 1 FROM pg_constraint c
        WHERE c.contype='f' AND (
            c.conrelid IN (SELECT to_regclass('public.'||name) FROM unnest(legacy) name)
            OR c.confrelid IN (SELECT to_regclass('public.'||name) FROM unnest(legacy) name)
        )
    ) OR EXISTS (
        SELECT 1 FROM pg_depend d
        JOIN pg_rewrite r ON r.oid=d.objid
        WHERE d.refobjid IN (SELECT to_regclass('public.'||name) FROM unnest(legacy) name)
    ) OR EXISTS (
        SELECT 1 FROM information_schema.triggers t
        WHERE t.event_object_schema='public' AND t.event_object_table=ANY(legacy)
    ) THEN RAISE EXCEPTION 'Live database dependency found on legacy tables'; END IF;
END $$;

DROP TABLE IF EXISTS public.candidate_company_contacts RESTRICT;
DROP TABLE IF EXISTS public.candidate_hotel_contacts RESTRICT;
DROP TABLE IF EXISTS public.candidate_company_provenance RESTRICT;
DROP TABLE IF EXISTS public.candidate_hotel_provenance RESTRICT;
DROP TABLE IF EXISTS public.candidate_company_screening RESTRICT;
DROP TABLE IF EXISTS public.candidate_companies RESTRICT;
DROP TABLE IF EXISTS public.candidate_hotels RESTRICT;
COMMIT;
