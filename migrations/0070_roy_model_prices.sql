-- a14-budget: цена владельца поверх базовой таблицы OpenRouter.
-- Положить как backend/alembic/versions/0070_roy_model_prices.py (или применить SQL вручную).

CREATE TABLE IF NOT EXISTS roy_model_prices (
    model text PRIMARY KEY,
    input_usd_per_mtok numeric(24,12) NOT NULL CHECK (input_usd_per_mtok >= 0),
    output_usd_per_mtok numeric(24,12) NOT NULL CHECK (output_usd_per_mtok >= 0),
    updated_by uuid,
    updated_at timestamptz NOT NULL DEFAULT clock_timestamp()
);

GRANT SELECT, INSERT, UPDATE ON roy_model_prices TO swarmdeck_runtime;
