-- Store the event time supplied by the seller with each quote.
BEGIN;

ALTER TABLE seller_quotes ADD COLUMN event_time TIME;

COMMIT;
