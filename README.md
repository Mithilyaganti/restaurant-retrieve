# Restaurant Map Import Pipeline

Python CLI pipeline that scrapes Google Maps restaurants through Apify and inserts them into an existing PostgreSQL/Supabase `restaurants` table.

No UI is included.

## Setup

Install dependencies:

```bash
pip install -r requirements.txt
```

Create your local `.env` from the example:

```bash
cp .env.example .env
```

On Windows PowerShell, use:

```powershell
copy .env.example .env
```

Fill in:

```env
APIFY_API_TOKEN=
DB_HOST=
DB_PORT=5432
DB_NAME=
DB_USER=
DB_PASSWORD=
DB_SSLMODE=prefer
GRID_STEP_KM=5
SEARCH_TERMS=restaurant,cafe,bar,bistro,diner,eatery
```

For local Postgres, this is usually enough:

```env
DB_HOST=localhost
DB_PORT=5432
DB_NAME=postgres
DB_USER=postgres
DB_PASSWORD=postgres
DB_SSLMODE=prefer
```

If you see `Connection refused` for `localhost:5432`, local Postgres is not running
or is not installed/listening on that port. Start the PostgreSQL Windows service,
start your Docker Postgres container, or update `DB_HOST` and `DB_PORT` to match
the actual running database.

For Supabase, use the database values from Project Settings and set:

```env
DB_SSLMODE=require
```

## Database Migration

The existing `restaurants` table is fixed and must already exist. Do not recreate it.

For a fresh local Docker database only, create a compatible local development `restaurants` table first. Do not run this on production/Supabase if the real table already exists:

```bash
docker exec -i restaurant-postgres psql -U postgres -d postgres < local_restaurants_table.sql
```

Then create the support tables:

```bash
docker exec -i restaurant-postgres psql -U postgres -d postgres < migrations.sql
```

For Supabase, run `migrations.sql` in Supabase SQL Editor or through `psql`:

```bash
psql "postgresql://USER:PASSWORD@HOST:5432/DB_NAME?sslmode=require" -f migrations.sql
```

The Python script also verifies/creates the support tables on startup, but the main `restaurants` table must already exist.

The migration creates:

- `restaurant_scrape_meta`
- `restaurant_images`
- `grid_progress`
- required indexes
- `pgcrypto` extension if missing

## Apify Token

Create an Apify account at `https://apify.com` and copy your API token into `.env`.

Apify's free monthly credit is typically enough for a small test run, but the exact amount and pricing can change. The actor used by this pipeline is:

```text
compass/crawler-google-places
```

## Run

```bash
python main.py "Singapore"
python main.py "Maldives"
```

Recommended `GRID_STEP_KM`:

- Small island nations such as Singapore, Maldives, Bahrain: `2`
- Medium countries: `5`
- Large countries: `10` or higher

The pipeline writes logs to both the console and `pipeline.log`.

## Local WSL + Docker Quickstart

If running Docker inside WSL:

```bash
cd /mnt/c/users/mithi/Desktop/mithil/restaurant-map
docker run --name restaurant-postgres \
  -e POSTGRES_PASSWORD=postgres \
  -e POSTGRES_DB=postgres \
  -p 5432:5432 \
  -d postgres:16
```

Create `.env`:

```env
APIFY_API_TOKEN=your_apify_token
DB_HOST=localhost
DB_PORT=5432
DB_NAME=postgres
DB_USER=postgres
DB_PASSWORD=postgres
DB_SSLMODE=prefer
GRID_STEP_KM=10
SEARCH_TERMS=restaurant,cafe,bar,bistro,diner,eatery
```

Install Python dependencies:

```bash
sudo apt update
sudo apt install -y python3-venv python3-pip
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

Create local tables and run:

```bash
docker exec -i restaurant-postgres psql -U postgres -d postgres < local_restaurants_table.sql
docker exec -i restaurant-postgres psql -U postgres -d postgres < migrations.sql
python main.py "Mauritius"
```

## Idempotency And Recovery

On startup, the pipeline generates the country grid and inserts it into `grid_progress` with `ON CONFLICT DO NOTHING`.
The grid is clipped to the Nominatim country GeoJSON polygon when available, so
the script avoids spending Apify calls on most ocean or empty bounding-box cells.

Re-running the same command safely:

- skips grid cells already marked `completed`
- retries cells marked `failed`
- skips places already present in `restaurant_scrape_meta`
- commits after every fully processed restaurant

This keeps completed work and avoids wasting Apify calls on completed cells.

## Useful Checks

Total restaurants:

```bash
docker exec -it restaurant-postgres psql -U postgres -d postgres -P pager=off -c "
SELECT COUNT(*) AS total_restaurants FROM restaurants;
"
```

Restaurants with/without cover images:

```bash
docker exec -it restaurant-postgres psql -U postgres -d postgres -P pager=off -c "
SELECT
  COUNT(*) AS total_restaurants,
  COUNT(*) FILTER (WHERE cover_image IS NOT NULL) AS with_cover_image,
  COUNT(*) FILTER (WHERE cover_image IS NULL) AS without_cover_image
FROM restaurants;
"
```

Total saved image URLs:

```bash
docker exec -it restaurant-postgres psql -U postgres -d postgres -P pager=off -c "
SELECT COUNT(*) AS total_image_urls FROM restaurant_images;
"
```

Grid progress:

```bash
docker exec -it restaurant-postgres psql -U postgres -d postgres -P pager=off -c "
SELECT country, status, COUNT(*) AS cells, COALESCE(SUM(places_found), 0) AS places_found
FROM grid_progress
GROUP BY country, status
ORDER BY country, status;
"
```

Sample inserted restaurants:

```bash
docker exec -it restaurant-postgres psql -U postgres -d postgres -P pager=off -c "
SELECT name, city, latitude, longitude, cover_image
FROM restaurants
ORDER BY created_at DESC
LIMIT 10;
"
```

## Example SQL Queries

All restaurants in DB:

```sql
SELECT name, city, cover_image FROM restaurants ORDER BY created_at DESC;
```

All images for a restaurant:

```sql
SELECT image_url, image_category FROM restaurant_images
WHERE restaurant_id = '<uuid>';
```

Grid run audit:

```sql
SELECT country, status, COUNT(*), SUM(places_found)
FROM grid_progress GROUP BY country, status;
```

Failed cells to retry:

```sql
SELECT cell_lat, cell_lng FROM grid_progress WHERE status = 'failed';
```

Duplicate check:

```sql
SELECT google_place_id, COUNT(*) FROM restaurant_scrape_meta
GROUP BY google_place_id HAVING COUNT(*) > 1;
```
