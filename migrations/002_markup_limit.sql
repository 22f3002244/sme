-- Apply once to an existing PostgreSQL database before deploying.
-- For SQLite, run 002_markup_limit_sqlite.py from the repository root.
ALTER TABLE listings DROP CONSTRAINT ck_listings_markup_range;
ALTER TABLE listings ADD CONSTRAINT ck_listings_markup_range
    CHECK (markup_percent BETWEEN 0 AND 10);

ALTER TABLE listings DROP CONSTRAINT ck_listings_price_cap;
ALTER TABLE listings ADD CONSTRAINT ck_listings_price_cap
    CHECK (unit_price_paise * 100 <= paid_unit_paise * 110);
