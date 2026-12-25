-- Read-only PostgreSQL checks. Run against the intended database before 003.
BEGIN TRANSACTION READ ONLY;

SELECT current_database() AS database_name, current_schema() AS schema_name;

-- Check listings.id is uuid and inspect the existing proof table, if any.
SELECT table_name, column_name, data_type, is_nullable, column_default
FROM information_schema.columns
WHERE table_schema = current_schema()
  AND (table_name = 'proof_recordings'
       OR (table_name = 'listings' AND column_name IN ('id', 'markup_percent',
           'unit_price_paise', 'paid_unit_paise'))
       OR (table_name = 'orders' AND column_name IN ('subtotal_paise', 'buyer_fee_paise',
           'seller_fee_paise', 'buyer_fee_percent', 'seller_fee_percent')))
ORDER BY table_name, ordinal_position;

-- Check the listing constraints from 002 and any proof table constraints.
SELECT t.relname AS table_name, c.conname AS constraint_name,
       pg_get_constraintdef(c.oid) AS definition
FROM pg_constraint c
JOIN pg_class t ON t.oid = c.conrelid
JOIN pg_namespace n ON n.oid = t.relnamespace
WHERE n.nspname = current_schema()
  AND t.relname IN ('listings', 'proof_recordings')
ORDER BY t.relname, c.conname;

SELECT tablename, indexname, indexdef
FROM pg_indexes
WHERE schemaname = current_schema() AND tablename = 'proof_recordings'
ORDER BY indexname;

ROLLBACK;
