import argparse
import errno
import logging
import math
import os
import random
import re
import sys
import time
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple

import psycopg2
from apify_client import ApifyClient
from dotenv import load_dotenv
from geopy.geocoders import Nominatim
from psycopg2 import errors
from psycopg2.extras import Json, execute_values


BOOKING_TERMS = [
    "Please arrive 15 minutes prior to your reservation time.",
    "Booking valid for the specified number of guests entered during reservation.",
    "Cover charges upon entry are subject to the discretion of the restaurant.",
    "Additional service charges on the bill are at the restaurant's discretion.",
    "House rules are to be observed at all times.",
    "Special requests will be accommodated at the restaurant's discretion.",
    "Offers can be availed only by paying via PassPrive.",
    "Cover charges cannot be refunded if slot is cancelled within 30 minutes of slot start time.",
    "Other T&Cs may apply.",
]

PRICE_TO_COST = {
    "$": 500,
    "$$": 1500,
    "$$$": 3000,
    "$$$$": 6000,
}

SUPPORT_TABLES_SQL = """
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
"""


def setup_logging() -> None:
    formatter = logging.Formatter("%(asctime)s - %(levelname)s - %(message)s")
    root = logging.getLogger()
    root.setLevel(logging.INFO)
    root.handlers.clear()

    console_handler = logging.StreamHandler(sys.stdout)
    console_handler.setFormatter(formatter)
    root.addHandler(console_handler)

    file_handler = logging.FileHandler("pipeline.log", encoding="utf-8")
    file_handler.setFormatter(formatter)
    root.addHandler(file_handler)


def parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="Scrape restaurants from Google Maps via Apify and insert them into Supabase."
    )
    parser.add_argument("country", help='Country name, for example "Singapore"')
    return parser.parse_args()


def require_env(name: str) -> str:
    value = os.getenv(name)
    if not value:
        raise RuntimeError(f"Missing required environment variable: {name}")
    return value


def get_config() -> Dict[str, Any]:
    load_dotenv()
    search_terms = os.getenv("SEARCH_TERMS", "restaurant,cafe,bar,bistro,diner,eatery")
    terms = [term.strip() for term in search_terms.split(",") if term.strip()]
    if not terms:
        raise RuntimeError("SEARCH_TERMS must contain at least one search term.")

    return {
        "apify_token": require_env("APIFY_API_TOKEN"),
        "db_host": require_env("DB_HOST"),
        "db_port": os.getenv("DB_PORT", "5432"),
        "db_name": require_env("DB_NAME"),
        "db_user": require_env("DB_USER"),
        "db_password": os.getenv("DB_PASSWORD", ""),
        "db_sslmode": os.getenv("DB_SSLMODE", "prefer"),
        "grid_step_km": float(os.getenv("GRID_STEP_KM", "5")),
        "search_terms": terms,
        "search_terms_raw": ",".join(terms),
    }


def connect_db(config: Dict[str, Any]):
    params = {
        "host": config["db_host"],
        "port": config["db_port"],
        "dbname": config["db_name"],
        "user": config["db_user"],
        "password": config["db_password"],
        "sslmode": config["db_sslmode"],
    }

    for attempt in range(2):
        try:
            return psycopg2.connect(**params)
        except psycopg2.Error as exc:
            if attempt == 0:
                logging.error("Database connection failed: %s. Retrying in 5 seconds...", exc)
                time.sleep(5)
                continue
            raise RuntimeError(format_db_connection_error(exc, config)) from exc

    raise RuntimeError("Database connection failed.")


def format_db_connection_error(exc: psycopg2.Error, config: Dict[str, Any]) -> str:
    message = str(exc)
    host = config["db_host"]
    port = config["db_port"]
    refused_markers = [
        "Connection refused",
        "actively refused",
        str(errno.ECONNREFUSED),
        "10061",
    ]

    if any(marker in message for marker in refused_markers):
        return (
            "Database connection failed after retry: no PostgreSQL server is accepting "
            f"connections at {host}:{port}. Start/install local Postgres, or update "
            "DB_HOST/DB_PORT in .env to the running database. On Windows, check "
            "'Services' for a PostgreSQL service or start your Docker/Postgres instance."
        )

    return f"Database connection failed after retry: {exc}"


def geocode_country(country: str) -> Tuple[Tuple[float, float, float, float], Optional[Dict[str, Any]]]:
    geolocator = Nominatim(user_agent="restaurant-map-apify-importer")
    location = geolocator.geocode(country, exactly_one=True, timeout=20, geometry="geojson")
    if not location or not location.raw.get("boundingbox"):
        raise RuntimeError(f"Could not geocode country or find bounding box: {country}")

    south, north, west, east = [float(value) for value in location.raw["boundingbox"]]
    return (south, north, west, east), location.raw.get("geojson")


def point_in_ring(lat: float, lng: float, ring: Sequence[Sequence[float]]) -> bool:
    inside = False
    if len(ring) < 3:
        return False

    j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        intersects = ((yi > lat) != (yj > lat)) and (
            lng < (xj - xi) * (lat - yi) / ((yj - yi) or 0.000000001) + xi
        )
        if intersects:
            inside = not inside
        j = i

    return inside


def point_in_polygon(lat: float, lng: float, polygon: Sequence[Sequence[Sequence[float]]]) -> bool:
    if not polygon:
        return False
    outer_ring = polygon[0]
    holes = polygon[1:]
    if not point_in_ring(lat, lng, outer_ring):
        return False
    return not any(point_in_ring(lat, lng, hole) for hole in holes)


def point_in_geojson(lat: float, lng: float, geojson: Optional[Dict[str, Any]]) -> bool:
    if not geojson:
        return True

    geometry_type = geojson.get("type")
    coordinates = geojson.get("coordinates") or []

    if geometry_type == "Polygon":
        return point_in_polygon(lat, lng, coordinates)
    if geometry_type == "MultiPolygon":
        return any(point_in_polygon(lat, lng, polygon) for polygon in coordinates)

    return True


def generate_grid(
    bbox: Tuple[float, float, float, float],
    step_km: float,
    geojson: Optional[Dict[str, Any]] = None,
) -> List[Tuple[float, float]]:
    min_lat, max_lat, min_lng, max_lng = bbox
    lat_step = step_km / 111.0
    cells: List[Tuple[float, float]] = []
    lat = min_lat

    while lat <= max_lat:
        lat_radians = math.radians(lat)
        lng_divisor = 111.0 * max(math.cos(lat_radians), 0.000001)
        lng_step = step_km / lng_divisor
        lng = min_lng

        while lng <= max_lng:
            rounded_lat = round(lat, 6)
            rounded_lng = round(lng, 6)
            if point_in_geojson(rounded_lat, rounded_lng, geojson):
                cells.append((rounded_lat, rounded_lng))
            lng += lng_step

        lat += lat_step

    return cells


def insert_grid_cells(
    conn,
    country: str,
    cells: Sequence[Tuple[float, float]],
    step_km: float,
    search_terms: str,
) -> None:
    rows = [(country, lat, lng, step_km, search_terms) for lat, lng in cells]
    with conn.cursor() as cur:
        execute_values(
            cur,
            """
            INSERT INTO grid_progress (country, cell_lat, cell_lng, step_km, search_terms)
            VALUES %s
            ON CONFLICT (country, cell_lat, cell_lng, step_km, search_terms) DO NOTHING
            """,
            rows,
        )
    conn.commit()


def get_cell_status(conn, country: str, lat: float, lng: float, step_km: float, search_terms: str) -> str:
    with conn.cursor() as cur:
        cur.execute(
            """
            SELECT status
            FROM grid_progress
            WHERE country = %s
              AND cell_lat = %s
              AND cell_lng = %s
              AND step_km = %s
              AND search_terms = %s
            """,
            (country, lat, lng, step_km, search_terms),
        )
        row = cur.fetchone()
    return row[0] if row else "pending"


def mark_cell_started(conn, country: str, lat: float, lng: float, step_km: float, search_terms: str) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE grid_progress
            SET status = 'pending',
                started_at = NOW(),
                completed_at = NULL,
                error_msg = NULL
            WHERE country = %s
              AND cell_lat = %s
              AND cell_lng = %s
              AND step_km = %s
              AND search_terms = %s
            """,
            (country, lat, lng, step_km, search_terms),
        )
    conn.commit()


def mark_cell_completed(
    conn,
    country: str,
    lat: float,
    lng: float,
    step_km: float,
    search_terms: str,
    places_found: int,
) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE grid_progress
            SET status = 'completed',
                places_found = %s,
                completed_at = NOW(),
                error_msg = NULL
            WHERE country = %s
              AND cell_lat = %s
              AND cell_lng = %s
              AND step_km = %s
              AND search_terms = %s
            """,
            (places_found, country, lat, lng, step_km, search_terms),
        )
    conn.commit()


def mark_cell_failed(
    conn,
    country: str,
    lat: float,
    lng: float,
    step_km: float,
    search_terms: str,
    error_msg: str,
) -> None:
    conn.rollback()
    with conn.cursor() as cur:
        cur.execute(
            """
            UPDATE grid_progress
            SET status = 'failed',
                error_msg = %s
            WHERE country = %s
              AND cell_lat = %s
              AND cell_lng = %s
              AND step_km = %s
              AND search_terms = %s
            """,
            (error_msg[:2000], country, lat, lng, step_km, search_terms),
        )
    conn.commit()


def load_seen_place_ids(conn) -> set:
    with conn.cursor() as cur:
        cur.execute("SELECT google_place_id FROM restaurant_scrape_meta")
        return {row[0] for row in cur.fetchall()}


def ensure_support_tables(conn) -> None:
    try:
        with conn.cursor() as cur:
            cur.execute(SUPPORT_TABLES_SQL)
        conn.commit()
    except psycopg2.Error as exc:
        conn.rollback()
        message = str(exc)
        if "restaurants" in message and "does not exist" in message:
            raise RuntimeError(
                "The fixed restaurants table does not exist in this database. "
                "Create/import restaurants first, then rerun this script. "
                "The pipeline will only create the support tables."
            ) from exc
        raise RuntimeError(f"Failed to create/verify support tables: {exc}") from exc


def slugify(name: str, city: Optional[str], google_place_id: str, extra_suffix: Optional[str] = None) -> str:
    base = f"{name.lower()}-{(city or '').lower()}"
    cleaned = re.sub(r"[^a-z0-9]+", "-", base)
    cleaned = re.sub(r"-+", "-", cleaned).strip("-")
    suffix = google_place_id[-6:]
    slug = f"{cleaned}-{suffix}" if cleaned else suffix
    if extra_suffix:
        slug = f"{slug}-{extra_suffix}"
    return slug


def safe_images(place: Dict[str, Any]) -> List[Dict[str, Any]]:
    normalized_images: List[Dict[str, Any]] = []

    images = place.get("images") or []
    if isinstance(images, list):
        for image in images:
            if isinstance(image, dict):
                image_url = image.get("imageUrl") or image.get("url")
                if image_url:
                    normalized = dict(image)
                    normalized["imageUrl"] = image_url
                    normalized_images.append(normalized)
            elif isinstance(image, str):
                normalized_images.append({"imageUrl": image})

    image_urls = place.get("imageUrls") or []
    if isinstance(image_urls, list):
        existing_urls = {image.get("imageUrl") for image in normalized_images}
        for image_url in image_urls:
            if isinstance(image_url, str) and image_url not in existing_urls:
                normalized_images.append({"imageUrl": image_url})
                existing_urls.add(image_url)

    top_level_image_url = place.get("imageUrl") or place.get("thumbnailUrl")
    if isinstance(top_level_image_url, str):
        existing_urls = {image.get("imageUrl") for image in normalized_images}
        if top_level_image_url not in existing_urls:
            normalized_images.insert(0, {"imageUrl": top_level_image_url})

    return normalized_images


def first_image_url(place: Dict[str, Any]) -> Optional[str]:
    images = safe_images(place)
    if not images:
        return None
    return images[0].get("imageUrl")


def parse_location(place: Dict[str, Any]) -> Tuple[Optional[float], Optional[float]]:
    location = place.get("location") or {}
    if not isinstance(location, dict):
        return None, None
    return location.get("lat"), location.get("lng")


def place_inside_bbox(place: Dict[str, Any], bbox: Tuple[float, float, float, float]) -> bool:
    lat, lng = parse_location(place)
    if lat is None or lng is None:
        return False

    try:
        lat_float = float(lat)
        lng_float = float(lng)
    except (TypeError, ValueError):
        return False

    min_lat, max_lat, min_lng, max_lng = bbox
    return min_lat <= lat_float <= max_lat and min_lng <= lng_float <= max_lng


def cost_for_two(price: Optional[str]) -> Optional[int]:
    return PRICE_TO_COST.get(price)


def insert_restaurant(conn, place: Dict[str, Any], slug: str):
    lat, lng = parse_location(place)
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO restaurants (
                name,
                phone,
                area,
                city,
                full_address,
                slug,
                cover_image,
                latitude,
                longitude,
                description,
                cost_for_two,
                is_active,
                owner_user_id,
                is_pure_veg,
                booking_enabled,
                avg_duration_minutes,
                max_bookings_per_slot,
                advance_booking_days,
                modification_available,
                modification_cutoff_minutes,
                cancellation_available,
                cancellation_cutoff_minutes,
                cover_charge_enabled,
                cover_charge_amount,
                is_advertised,
                ad_priority,
                ad_starts_at,
                ad_ends_at,
                ad_badge_text,
                booking_terms,
                menu_json
            )
            VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s, %s, %s, %s, %s, %s, %s, %s, %s, %s,
                %s
            )
            RETURNING id
            """,
            (
                place.get("title"),
                place.get("phone"),
                place.get("neighborhood") or place.get("subLocality"),
                place.get("city"),
                place.get("address"),
                slug,
                first_image_url(place),
                lat,
                lng,
                place.get("description"),
                cost_for_two(place.get("price")),
                not bool(place.get("permanentlyClosed", False)),
                None,
                False,
                True,
                90,
                None,
                30,
                True,
                10,
                True,
                10,
                False,
                None,
                False,
                None,
                None,
                None,
                None,
                BOOKING_TERMS,
                None,
            ),
        )
        return cur.fetchone()[0]


def insert_meta(conn, restaurant_id: str, google_place_id: str, place: Dict[str, Any]) -> None:
    with conn.cursor() as cur:
        cur.execute(
            """
            INSERT INTO restaurant_scrape_meta (
                restaurant_id,
                google_place_id,
                apify_raw,
                scraped_at
            )
            VALUES (%s, %s, %s, NOW())
            """,
            (restaurant_id, google_place_id, Json(place)),
        )


def normalized_uploaded_at(value: Any) -> Optional[Any]:
    if value in ("", None):
        return None
    return value


def insert_images(conn, restaurant_id: str, place: Dict[str, Any]) -> int:
    images = safe_images(place)
    image_categories = place.get("imageCategories") or []
    category_text = None
    if isinstance(image_categories, list) and image_categories:
        category_text = ",".join(str(category) for category in image_categories)

    rows = []
    for index, image in enumerate(images):
        image_url = image.get("imageUrl")
        if not image_url:
            continue
        rows.append(
            (
                restaurant_id,
                image_url,
                image.get("authorName"),
                image.get("authorUrl"),
                normalized_uploaded_at(image.get("uploadedAt")),
                category_text if index == 0 else None,
            )
        )

    if not rows:
        return 0

    with conn.cursor() as cur:
        execute_values(
            cur,
            """
            INSERT INTO restaurant_images (
                restaurant_id,
                image_url,
                author_name,
                author_url,
                uploaded_at,
                image_category
            )
            VALUES %s
            ON CONFLICT (restaurant_id, image_url) DO NOTHING
            """,
            rows,
        )

    return len(rows)


def process_place(
    conn,
    place: Dict[str, Any],
    seen_place_ids: set,
    country_bbox: Tuple[float, float, float, float],
) -> bool:
    google_place_id = place.get("placeId")
    name = place.get("title")

    if not google_place_id:
        logging.warning("Skipped place without google_place_id")
        return False
    if not place_inside_bbox(place, country_bbox):
        logging.info("Skipped outside country bbox: %s | google_place_id: %s", name, google_place_id)
        return False
    if google_place_id in seen_place_ids:
        logging.info("Skipped duplicate: %s", google_place_id)
        return False
    if not name:
        logging.warning("Skipped place without title | google_place_id: %s", google_place_id)
        return False

    city = place.get("city")
    slug = slugify(name, city, google_place_id)

    for attempt in range(2):
        try:
            restaurant_id = insert_restaurant(conn, place, slug)
            insert_meta(conn, restaurant_id, google_place_id, place)
            image_count = insert_images(conn, restaurant_id, place)
            conn.commit()
            seen_place_ids.add(google_place_id)
            logging.info(
                "Inserted: %s | google_place_id: %s | images: %s",
                name,
                google_place_id,
                image_count,
            )
            return True
        except errors.UniqueViolation as exc:
            conn.rollback()
            if attempt == 0 and "slug" in str(exc).lower():
                slug = slugify(name, city, google_place_id, f"{random.randrange(16**4):04x}")
                continue
            logging.error("Unique constraint failed for %s: %s", google_place_id, exc)
            return False
        except Exception as exc:
            conn.rollback()
            logging.exception("Failed to insert place %s: %s", google_place_id, exc)
            return False

    return False


def scrape_cell(client: ApifyClient, search_terms: Sequence[str], lat: float, lng: float) -> Iterable[Dict[str, Any]]:
    actor_input = {
        "searchStringsArray": list(search_terms),
        "lat": str(lat),
        "lng": str(lng),
        "zoom": 14,
        "maxCrawledPlacesPerSearch": 60,
        "language": "en",
        "maxImages": 10,
        "scrapePlaceDetailPage": True,
        "scrapeImageAuthors": True,
        "scrapeContacts": False,
    }
    run = client.actor("compass/crawler-google-places").call(run_input=actor_input)
    return client.dataset(run["defaultDatasetId"]).iterate_items()


def run_pipeline() -> None:
    setup_logging()
    args = parse_args()

    try:
        config = get_config()
        conn = connect_db(config)
    except Exception as exc:
        logging.error("%s", exc)
        sys.exit(1)

    client = ApifyClient(config["apify_token"])
    total_inserted = 0

    try:
        bbox, geojson = geocode_country(args.country)
        cells = generate_grid(bbox, config["grid_step_km"], geojson)
        logging.info(
            "Country: %s | Bounding box: %s | Total grid cells: %s",
            args.country,
            bbox,
            len(cells),
        )

        ensure_support_tables(conn)
        insert_grid_cells(
            conn,
            args.country,
            cells,
            config["grid_step_km"],
            config["search_terms_raw"],
        )
        seen_place_ids = load_seen_place_ids(conn)

        for index, (lat, lng) in enumerate(cells, start=1):
            status = get_cell_status(
                conn,
                args.country,
                lat,
                lng,
                config["grid_step_km"],
                config["search_terms_raw"],
            )

            if status == "completed":
                logging.info(
                    "Cell %s/%s at (%s,%s) — skipping (already completed)",
                    index,
                    len(cells),
                    lat,
                    lng,
                )
                continue

            logging.info("Cell %s/%s at (%s,%s) — processing", index, len(cells), lat, lng)
            mark_cell_started(
                conn,
                args.country,
                lat,
                lng,
                config["grid_step_km"],
                config["search_terms_raw"],
            )

            inserted_for_cell = 0
            try:
                for item in scrape_cell(client, config["search_terms"], lat, lng):
                    if not isinstance(item, dict):
                        continue
                    if process_place(conn, item, seen_place_ids, bbox):
                        inserted_for_cell += 1
                        total_inserted += 1

                mark_cell_completed(
                    conn,
                    args.country,
                    lat,
                    lng,
                    config["grid_step_km"],
                    config["search_terms_raw"],
                    inserted_for_cell,
                )
                logging.info(
                    "Cell %s done — %s new places found. Total unique so far: %s",
                    index,
                    inserted_for_cell,
                    len(seen_place_ids),
                )
            except Exception as exc:
                logging.exception("Cell %s failed: %s", index, exc)
                mark_cell_failed(
                    conn,
                    args.country,
                    lat,
                    lng,
                    config["grid_step_km"],
                    config["search_terms_raw"],
                    str(exc),
                )
                continue

        logging.info("DONE. Total restaurants inserted: %s", total_inserted)
    finally:
        conn.close()


if __name__ == "__main__":
    run_pipeline()
