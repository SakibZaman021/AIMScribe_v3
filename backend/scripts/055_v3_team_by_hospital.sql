-- ============================================================
-- 055: data collectors belong to a hospital; researchers add them (30 Nov 2026)
--
-- The owner asked that a researcher may add and remove the data collectors
-- of the hospitals they look after (team.py), and that a collector is given
-- a hospital, not a "place". Underneath, a hospital's collectors still share
-- a place (its shift times); team.py finds or makes the hospital's own.
--
-- Additions only: one new column. No row is deleted.
--   * places.hidden_at: a place left with no hospital and no data collector
--     (six on the live server: "karail", "Dhalpur", two Susastho ones...) is
--     hidden from the Places panel. It stays in the table, and its shifts in
--     the shift log keep their place.
--   * The place "AALO_NARYANGANJ" (a typo) held two Narayanganj collectors
--     but no hospital, so they saw nothing and heard nothing. AALO_NARAYANGANJ
--     is put in it, when the hospital is in no other place.
-- ============================================================

BEGIN;

ALTER TABLE places ADD COLUMN IF NOT EXISTS hidden_at TIMESTAMP WITH TIME ZONE;

INSERT INTO place_hospitals (place_id, hospital_id)
SELECT p.place_id, 'AALO_NARAYANGANJ'
  FROM places p
 WHERE p.name = 'AALO_NARYANGANJ'
   AND EXISTS (SELECT 1 FROM hospitals h WHERE h.hospital_id = 'AALO_NARAYANGANJ')
   AND NOT EXISTS (SELECT 1 FROM place_hospitals x
                    WHERE x.hospital_id = 'AALO_NARAYANGANJ' AND x.removed_at IS NULL)
ON CONFLICT (place_id, hospital_id) DO UPDATE SET removed_at = NULL;

UPDATE places p SET hidden_at = now()
 WHERE p.hidden_at IS NULL
   AND NOT EXISTS (SELECT 1 FROM place_hospitals h
                    WHERE h.place_id = p.place_id AND h.removed_at IS NULL)
   AND NOT EXISTS (SELECT 1 FROM portal_people c
                    WHERE c.place_id = p.place_id AND c.removed_at IS NULL);

COMMIT;
