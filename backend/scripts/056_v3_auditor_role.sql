-- ================================================================
-- 056 - an auditor role on the portal (1 Dec 2026)
--
-- The people who use the prescription-audit dashboard (Dibya's service, on
-- the gateway's :8444 door). They sign in with Google like everyone else, but
-- their login opens the audit dashboard and its transcripts only: to the
-- recording dashboard, the database viewer and every admin route they are not
-- signed in at all (portal.person_for never returns them).
--
-- The one object touched is portal_people's role CHECK, widened to also
-- accept 'auditor'. Nothing is deleted or changed. Safe to run twice.
-- ================================================================
BEGIN;

DO $$
DECLARE
    c record;
BEGIN
    FOR c IN SELECT conname FROM pg_constraint
              WHERE conrelid = 'portal_people'::regclass AND contype = 'c'
                AND pg_get_constraintdef(oid) LIKE '%role%'
    LOOP
        EXECUTE format('ALTER TABLE portal_people DROP CONSTRAINT %I', c.conname);
    END LOOP;
END $$;
ALTER TABLE portal_people ADD CONSTRAINT portal_people_role_check
    CHECK (role IN ('admin', 'cmed', 'researcher', 'collector', 'auditor'));

COMMIT;
