# Hitch Hiker

A FastAPI backend for planning transport routes, estimating fares and travel times, and saving trips. The current data setup targets Abuja, Nigeria.

## Setup

Requires Python 3.11 or 3.12, PostgreSQL, and Linux.

```sh
git clone https://github.com/nduonofitdavid/hitch-hiker.git
cd hitch-hiker
python -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
```

Create a PostgreSQL database and add `app/.env`, replacing the placeholder credentials and paths:

```dotenv
PROJECT_NAME="Hitch Hiker"
SECRET_KEY=replace-with-a-random-secret-at-least-32-characters
DATABASE_URL=postgresql+psycopg://user:password@localhost:5432/hitch_hiker
FIRST_SUPERUSER=admin@example.com
FIRST_SUPERUSER_PASSWORD=replace-with-a-strong-password
OPTIMISTIC_SPEED=40
STANDARD_PRICE=100
BASE_PRICE=200
ROUTABLE=["primary", "residential"]
ROAD_PENALTY={"primary": 1.0, "residential": 1.2}
OSM_DATA_PATH=/absolute/path/to/abuja.osm.pbf
```

Supply a local OpenStreetMap `.osm.pbf` extract at `OSM_DATA_PATH`. Speed is in km/h; `STANDARD_PRICE` is the minimum positive fare and `BASE_PRICE` the fare per started 100 metres, in NGN. Adjust these values for your data.

Run migrations and create the administrator from the repository root:

```sh
python -m alembic -c app/alembic.ini upgrade head
python -m app.initial_data
```

For transit routing, import stop and route data:

```sh
python -m app.initial_data --seed-transit --stops /path/to/data.json --routes /path/to/route.json
```

Both seed files are JSON arrays. Stops require integer `id`, `name`, `latitude`, and `longitude`. Routes require `start` and `end` stop IDs, nonnegative `price` with at most two decimal places, positive `time`, and boolean `bi_directional`.

## Usage

```sh
uvicorn app.main:app --reload
```

Open [the API docs](http://127.0.0.1:8000/docs) and select **Authorize** using the administrator's email as the username and the configured password. API routes use the `/api/v1` prefix; the docs describe requests for routing, places, contributions, and trip history.

Distances are metres, durations minutes, and prices NGN.

## Reviewed walking transfers

Run the migrations before starting the new API. Administrators can create a
directed connection with `POST /api/v1/admin/walking-segments`:

```json
{
  "from_stop_id": "<alighting-stop-uuid>",
  "to_stop_id": "<pickup-stop-uuid>",
  "time": 4,
  "geometry": [[7.40, 9.06], [7.401, 9.061], [7.402, 9.06]],
  "is_active": true
}
```

Replace the example with surveyed platform IDs and the actual pedestrian path.
Stored walking geometry uses `[longitude, latitude]`; itinerary responses retain
`[latitude, longitude]`. A path requires at least two finite points and must begin
and end within 20 metres of its physical stops. No additional snap connector is
drawn. Walking is free; duration is positive minutes. Reversing a path requires a
separate reviewed record. Creating a walk does not create cab service at its end:
the pickup stop needs an explicit directed paid ride to the next stop.

Use `GET /api/v1/admin/walking-segments` to list paths,
`PUT /api/v1/admin/walking-segments/{id}` to replace one, or
`PUT /api/v1/admin/walking-segments/{id}/activity?is_active=false` to withdraw it.
Graph revisions update in the same transaction. Inactive endpoint stops suppress
their walking connections. A stop edit cannot detach a stored walking path.
Existing unmigrated single-stop walking tables require manual endpoint
reconciliation; migration stops without changing those rows.

Both `/api/v1/trip/` and `/api/v1/trip/transit` can select rides and reviewed walks.
Each ride represents one paid boarding; a walk ends any previous ride and the next
ride pays its own recorded fare. Cheapest means fare then time; fastest means time
then fare. Walking blocks have `walking_segment_id`, `leg_type=transfer_walk`, and
no `route_id`. Access/egress walks have separate leg types. Same-endpoint rides and
walks remain independent alternatives.

An exact coordinate at a platform stays attached to that physical stop. Other
coordinate access/egress requires a pedestrian network path without a straight
snap gap greater than one centimetre. Otherwise the API returns 422 and the rider
must use known stop IDs. This conservative limit prevents the current node-snapping
router from inventing a road crossing; general doorstep coverage still needs a
better pedestrian provider or verified access links. `/trip/default` is unchanged.

## Security and response changes

Account login holds a row lock through password-hash upgrade and token creation,
so a concurrent reset cannot restore the previous password. Password resets and
account access changes revoke older tokens. Public registration rejects extra
privilege fields. Profile names are trimmed, nonempty and at most 255 characters;
profile responses expose only the public account schema. Recovery email previews
contain a placeholder token; actual reset links are delivered through email.

Pending or rejected contributor creations must pass the review endpoint before
direct editing or activation. Walking publication is restricted to administrators.
Catalogue lookups omit internal creator IDs. Validation errors omit submitted
values, and API responses use `Cache-Control: no-store`.

Trip lists now return summaries without itinerary arrays. Retrieve a full saved
trip through `GET /api/v1/user/trips/{id}` or, for administrators,
`GET /api/v1/admin/trips/{id}`. User detail requests enforce ownership. Clients
that previously read geometry from summary responses must use these detail paths.

## Validation

```sh
pip install -r requirements-dev.txt
python -m pytest -q
```

Tests disable dotenv loading, use synthetic maps and disposable databases, and do
not contact the application's database or SMTP. PostgreSQL migration and login/reset
concurrency tests require local PostgreSQL binaries and a non-root test user; the
concurrency fixture starts and stops its own temporary Unix-socket server.

See [implementation-notes.md](implementation-notes.md) for decisions, measured
validation and remaining OSM/data limitations.

Licensed under the [MIT License](LICENSE).

## Administrator stop search

`GET /api/v1/admin/stops/search?name=central&is_active=true` searches literal, case-insensitive partial stop names. Administrator authorization is required. Names must have 2–128 characters after trimming; results are ordered by name and ID, with an 11-item default and a 20-item maximum. Use `offset` for pagination. Set `is_active=false` for restoration choices or omit it to include both states. Existing selections can be resolved with `stop_id` instead of a name. Public stop lookup behavior is unchanged.
