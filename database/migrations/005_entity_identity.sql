-- AI Radar V1.0 - product identity and update tracking
--
-- Duplicate prevention needs three distinct facts, and the URL/title keys alone
-- cannot express the third:
--
--   canonical_key      the exact artefact (same URL or upstream release id)
--   title_fingerprint  the same headline republished on a different URL
--   entity_key         the same product/tool/model regardless of version or wording
--
-- entity_key makes "GPT-5.1 is out" recognisable as an update to the already
-- delivered "GPT-5", so it is described as an update instead of being announced
-- again as if it were new. supersedes_key records which delivered discovery it
-- updates, which is the durable duplicate relationship the alert reads.
--
-- Idempotent: IF NOT EXISTS everywhere, so a re-run on a live database is safe.

ALTER TABLE discoveries ADD COLUMN IF NOT EXISTS entity_key text;
ALTER TABLE discoveries ADD COLUMN IF NOT EXISTS is_update boolean NOT NULL DEFAULT false;
ALTER TABLE discoveries ADD COLUMN IF NOT EXISTS supersedes_key text;

CREATE INDEX IF NOT EXISTS idx_discoveries_entity_key
    ON discoveries (entity_key);

CREATE INDEX IF NOT EXISTS idx_discoveries_entity_discovered
    ON discoveries (entity_key, discovered_at DESC);
