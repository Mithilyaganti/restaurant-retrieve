-- Local development bootstrap only.
-- Do not run this against a production/Supabase database where restaurants already exists.

CREATE EXTENSION IF NOT EXISTS "pgcrypto";

CREATE TABLE IF NOT EXISTS restaurants (
    id                          UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    name                        TEXT NOT NULL,
    phone                       TEXT,
    area                        TEXT,
    city                        TEXT,
    full_address                TEXT,
    slug                        TEXT UNIQUE NOT NULL,
    cover_image                 TEXT,
    latitude                    NUMERIC(9,6),
    longitude                   NUMERIC(9,6),
    description                 TEXT,
    cost_for_two                INTEGER,
    is_active                   BOOLEAN,
    owner_user_id               UUID,
    is_pure_veg                 BOOLEAN,
    booking_enabled             BOOLEAN DEFAULT true,
    avg_duration_minutes        INTEGER DEFAULT 90,
    max_bookings_per_slot       INTEGER,
    advance_booking_days        INTEGER DEFAULT 30,
    modification_available      BOOLEAN,
    modification_cutoff_minutes INTEGER,
    cancellation_available      BOOLEAN,
    cancellation_cutoff_minutes INTEGER,
    cover_charge_enabled        BOOLEAN DEFAULT false,
    cover_charge_amount         NUMERIC,
    is_advertised               BOOLEAN DEFAULT false,
    ad_priority                 INTEGER,
    ad_starts_at                TIMESTAMPTZ,
    ad_ends_at                  TIMESTAMPTZ,
    ad_badge_text               TEXT,
    booking_terms               TEXT[],
    menu_json                   JSONB,
    created_at                  TIMESTAMPTZ DEFAULT now()
);
