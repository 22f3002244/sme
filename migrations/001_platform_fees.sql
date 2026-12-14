-- Apply once to an existing database before starting the fee-enabled app.
-- Existing orders keep their historical totals and payouts without retroactive fees.
ALTER TABLE orders ADD COLUMN subtotal_paise BIGINT NOT NULL DEFAULT 0;
ALTER TABLE orders ADD COLUMN buyer_fee_paise BIGINT NOT NULL DEFAULT 0;
ALTER TABLE orders ADD COLUMN seller_fee_paise BIGINT NOT NULL DEFAULT 0;
ALTER TABLE orders ADD COLUMN buyer_fee_percent INTEGER NOT NULL DEFAULT 0;
ALTER TABLE orders ADD COLUMN seller_fee_percent INTEGER NOT NULL DEFAULT 0;

UPDATE orders SET subtotal_paise = total_paise;
