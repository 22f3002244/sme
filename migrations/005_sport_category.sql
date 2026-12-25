-- Apply once to PostgreSQL before deploying the Sport category.
BEGIN;

ALTER TABLE buyer_asks DROP CONSTRAINT IF EXISTS ck_buyer_asks_category;
UPDATE buyer_asks SET category = 'sport' WHERE category = 'cricket';
ALTER TABLE buyer_asks ADD CONSTRAINT ck_buyer_asks_category
    CHECK (category IN ('concerts', 'sport', 'comedy', 'movies', 'festivals'));

-- Keep the retained legacy listings table consistent if it is still present.
ALTER TABLE listings DROP CONSTRAINT IF EXISTS ck_listings_category;
UPDATE listings SET category = 'sport' WHERE category = 'cricket';
ALTER TABLE listings ADD CONSTRAINT ck_listings_category
    CHECK (category IN ('concerts', 'sport', 'comedy', 'movies', 'festivals'));

COMMIT;
