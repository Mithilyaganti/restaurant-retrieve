CREATE EXTENSION IF NOT EXISTS "pgcrypto";

CREATE TABLE IF NOT EXISTS restaurant_scrape_meta (
    id               UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    restaurant_id    UUID REFERENCES restaurants(id) ON DELETE CASCADE,
    google_place_id  TEXT UNIQUE NOT NULL,
    apify_raw        JSONB,
    scraped_at       TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS restaurant_images (
    id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    restaurant_id     UUID NOT NULL REFERENCES restaurants(id) ON DELETE CASCADE,
    image_url         TEXT NOT NULL,
    author_name       TEXT,
    author_url        TEXT,
    uploaded_at       TIMESTAMPTZ,
    image_category    TEXT,
    created_at        TIMESTAMPTZ DEFAULT now(),
    UNIQUE (restaurant_id, image_url)
);

CREATE TABLE IF NOT EXISTS grid_progress (
    id            UUID PRIMARY KEY DEFAULT gen_random_uuid(),
    country       TEXT NOT NULL,
    cell_lat      DOUBLE PRECISION NOT NULL,
    cell_lng      DOUBLE PRECISION NOT NULL,
    step_km       DOUBLE PRECISION NOT NULL,
    search_terms  TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'pending',
    places_found  INTEGER DEFAULT 0,
    error_msg     TEXT,
    started_at    TIMESTAMPTZ,
    completed_at  TIMESTAMPTZ,
    UNIQUE (country, cell_lat, cell_lng, step_km, search_terms)
);

CREATE INDEX IF NOT EXISTS idx_scrape_meta_place_id ON restaurant_scrape_meta(google_place_id);
CREATE INDEX IF NOT EXISTS idx_images_restaurant_id ON restaurant_images(restaurant_id);
CREATE INDEX IF NOT EXISTS idx_grid_progress_status ON grid_progress(status);
CREATE INDEX IF NOT EXISTS idx_grid_progress_country ON grid_progress(country);
