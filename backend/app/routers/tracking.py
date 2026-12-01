
"""Vehicle tracking with demonstration simulation and real GPS support.

Vehicles without a recent real GPS position receive simulated positions.
Simulated positions are illustrative and are not actual vehicle locations.
"""

from datetime import datetime, timedelta, timezone
from math import asin, cos, radians, sin, sqrt

from fastapi import APIRouter, Depends

from ..db import get_conn
from ..errors import ApiError
from ..schemas import LocationIn, PositionIn
from ..security import current_staff, require_manager
from ..services import audit

router = APIRouter(prefix="/tracking", tags=["Tracking"])

STALE_AFTER_MINUTES = 5
LOOKBACK_MINUTES = 15
MIN_MOVE_KM = 0.05
ARRIVED_KM = 0.2
MIN_SPEED_KMH = 5

SIMULATION_SPEED_KMH = 25.0

# Approximate demonstration starting point around Makola Market.
SIMULATION_START = (5.54807, -0.20693)

# Illustrative intermediate coordinates.
# These are not verified road-navigation paths.
SIMULATION_PATHS = {
    # Vehicle 1: Central - Madina
    1: [
        SIMULATION_START,
        (5.56500, -0.19800),
        (5.59000, -0.19000),
        (5.62500, -0.18000),
        (5.67717, -0.17131),
    ],

    # Vehicle 2: Central - Circle
    2: [
        SIMULATION_START,
        (5.55300, -0.21000),
        (5.56000, -0.21300),
        (5.56954, -0.21579),
    ],

    # Vehicle 3: Central - Kasoa
    3: [
        SIMULATION_START,
        (5.54500, -0.23500),
        (5.54000, -0.27500),
        (5.53800, -0.32000),
        (5.53449, -0.41679),
    ],

    # Vehicle 4: Central - Tema
    4: [
        SIMULATION_START,
        (5.56500, -0.18000),
        (5.58000, -0.14000),
        (5.61000, -0.09500),
        (5.64500, -0.05500),
        (5.66980, -0.01660),
    ],

    # Vehicle 5: Central - Achimota
    5: [
        SIMULATION_START,
        (5.56000, -0.21000),
        (5.57500, -0.22000),
        (5.59500, -0.22500),
        (5.61470, -0.22340),
    ],

    # Vehicle 6: Central - Amasaman
    6: [
        SIMULATION_START,
        (5.57000, -0.22500),
        (5.61000, -0.24500),
        (5.65000, -0.26500),
        (5.68000, -0.28000),
        (5.70180, -0.29470),
    ],

    # Vehicle 7: Central - Weija
    7: [
        SIMULATION_START,
        (5.55000, -0.23500),
        (5.55500, -0.27000),
        (5.56000, -0.30500),
        (5.57060, -0.33690),
    ],
}


def haversine_km(lat1, lon1, lat2, lon2) -> float:
    """Straight-line distance between two coordinates in kilometres."""
    lat1, lon1, lat2, lon2 = map(
        radians,
        (lat1, lon1, lat2, lon2),
    )

    a = (
        sin((lat2 - lat1) / 2) ** 2
        + cos(lat1) * cos(lat2)
        * sin((lon2 - lon1) / 2) ** 2
    )

    return 2 * 6371.0088 * asin(sqrt(a))


def _f(value):
    return None if value is None else float(value)


def _path_lengths(path):
    lengths = []

    for i in range(len(path) - 1):
        a = path[i]
        b = path[i + 1]

        lengths.append(
            haversine_km(a[0], a[1], b[0], b[1])
        )

    return lengths


def _position_on_path(path, travelled_km):
    """Find the interpolated position at a distance along a path."""

    lengths = _path_lengths(path)

    for i, segment_length in enumerate(lengths):
        if travelled_km <= segment_length:
            start = path[i]
            end = path[i + 1]

            fraction = (
                travelled_km / segment_length
                if segment_length > 0
                else 0
            )

            latitude = start[0] + (
                end[0] - start[0]
            ) * fraction

            longitude = start[1] + (
                end[1] - start[1]
            ) * fraction

            return latitude, longitude

        travelled_km -= segment_length

    return path[-1]


def simulate_vehicle(
    vehicle_id: int,
    now: datetime,
    destination_lat,
    destination_lon,
):
    """Generate a repeatable moving demonstration position."""

    path = SIMULATION_PATHS.get(vehicle_id)

    if (
        not path
        or destination_lat is None
        or destination_lon is None
    ):
        return None

    # Ensure the configured database destination is the final waypoint.
    path = list(path)
    path[-1] = (
        float(destination_lat),
        float(destination_lon),
    )

    outbound_lengths = _path_lengths(path)
    outbound_distance = sum(outbound_lengths)

    if outbound_distance <= 0:
        return None

    # Return along the same illustrative path.
    round_trip_path = path + list(reversed(path[:-1]))
    round_trip_distance = outbound_distance * 2

    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    # Different offsets make the vehicles appear at different positions.
    offsets = {
        1: 0.20,
        2: 0.55,
        3: 0.75,
        4: 0.35,
        5: 0.90,
        6: 0.45,
        7: 0.65,
    }

    elapsed_hours = (
        now.timestamp() / 3600
        + offsets.get(vehicle_id, 0)
    )

    travelled_km = (
        elapsed_hours * SIMULATION_SPEED_KMH
    ) % round_trip_distance

    latitude, longitude = _position_on_path(
        round_trip_path,
        travelled_km,
    )

    outbound = travelled_km < outbound_distance

    distance_to_destination = haversine_km(
        latitude,
        longitude,
        destination_lat,
        destination_lon,
    )

    if distance_to_destination <= ARRIVED_KM:
        direction = "arrived"
        eta = 0

    elif outbound:
        direction = "approaching"
        eta = max(
            1,
            round(
                distance_to_destination
                / SIMULATION_SPEED_KMH
                * 60
            ),
        )

    else:
        direction = "moving_away"
        eta = None

    return {
        "location_available": True,
        "latitude": latitude,
        "longitude": longitude,
        "recorded_at": now,
        "stale": False,
        "age_minutes": 0,
        "distance_km": round(distance_to_destination, 2),
        "direction": direction,
        "eta_minutes": eta,
        "speed_kmh": SIMULATION_SPEED_KMH,
        "is_simulated": True,
    }


def describe_real_position(history, dest_lat, dest_lon, now):
    """Calculate tracking information from actual recorded GPS positions."""

    if not history:
        return None

    latest = history[0]
    recorded_at = latest["recorded_at"]

    if recorded_at.tzinfo is None:
        recorded_at = recorded_at.replace(
            tzinfo=timezone.utc
        )

    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)

    age_min = max(
        0,
        (now - recorded_at).total_seconds() / 60,
    )

    stale = age_min > STALE_AFTER_MINUTES

    lat = float(latest["latitude"])
    lon = float(latest["longitude"])

    result = {
        "location_available": True,
        "latitude": lat,
        "longitude": lon,
        "recorded_at": latest["recorded_at"],
        "stale": stale,
        "age_minutes": round(age_min, 1),
        "distance_km": None,
        "direction": "unknown",
        "eta_minutes": None,
        "speed_kmh": _f(latest["speed_kmh"]),
        "is_simulated": False,
    }

    if dest_lat is None or dest_lon is None:
        result["direction"] = "no_destination"
        return result

    distance = haversine_km(
        lat,
        lon,
        dest_lat,
        dest_lon,
    )

    result["distance_km"] = round(distance, 2)

    if stale:
        return result

    if distance <= ARRIVED_KM:
        result["direction"] = "arrived"
        result["eta_minutes"] = 0
        return result

    earlier = None

    for position in history[1:]:
        earlier_time = position["recorded_at"]

        if earlier_time.tzinfo is None:
            earlier_time = earlier_time.replace(
                tzinfo=timezone.utc
            )

        if recorded_at - earlier_time > timedelta(
            minutes=LOOKBACK_MINUTES
        ):
            break

        moved = haversine_km(
            lat,
            lon,
            float(position["latitude"]),
            float(position["longitude"]),
        )

        if moved >= MIN_MOVE_KM:
            earlier = position
            break

    if earlier is None:
        result["direction"] = "stopped"
        return result

    before = haversine_km(
        float(earlier["latitude"]),
        float(earlier["longitude"]),
        dest_lat,
        dest_lon,
    )

    result["direction"] = (
        "approaching"
        if distance < before
        else "moving_away"
    )

    if result["direction"] == "approaching":
        speed = result["speed_kmh"]

        if speed is None:
            earlier_time = earlier["recorded_at"]

            if earlier_time.tzinfo is None:
                earlier_time = earlier_time.replace(
                    tzinfo=timezone.utc
                )

            hours = (
                recorded_at - earlier_time
            ).total_seconds() / 3600

            moved = haversine_km(
                lat,
                lon,
                float(earlier["latitude"]),
                float(earlier["longitude"]),
            )

            speed = moved / hours if hours > 0 else None

        if speed is not None and speed >= MIN_SPEED_KMH:
            result["eta_minutes"] = max(
                1,
                round(distance / speed * 60),
            )

            result["speed_kmh"] = round(speed, 1)

    return result


@router.get("/vehicles")
def tracked_vehicles(conn=Depends(get_conn, scope="function")):
    """Return all registered vehicles with real or simulated positions."""

    now = conn.execute(
        "SELECT CURRENT_TIMESTAMP AS t"
    ).fetchone()["t"]

    vehicles = conn.execute(
        """
        SELECT
            v.vehicle_id,
            v.registration_number,
            v.vehicle_status,
            r.route_name,
            de.destination_id,
            de.destination_name AS destination,
            de.latitude AS dest_lat,
            de.longitude AS dest_lon
        FROM vehicles v
        LEFT JOIN routes r
            ON r.route_id = v.route_id
        LEFT JOIN destinations de
            ON de.destination_id = r.destination_id
        ORDER BY v.registration_number
        """
    ).fetchall()

    result = []

    for vehicle in vehicles:
        vehicle_id = vehicle["vehicle_id"]

        destination_lat = _f(vehicle["dest_lat"])
        destination_lon = _f(vehicle["dest_lon"])

        history = conn.execute(
            """
            SELECT
                latitude,
                longitude,
                speed_kmh,
                recorded_at
            FROM vehicle_positions
            WHERE vehicle_id = %s
            ORDER BY recorded_at DESC, position_id DESC
            LIMIT 30
            """,
            (vehicle_id,),
        ).fetchall()

        # Prefer recent actual GPS data.
        real_info = None

        if history:
            latest_time = history[0]["recorded_at"]

            if latest_time.tzinfo is None:
                latest_time = latest_time.replace(
                    tzinfo=timezone.utc
                )

            comparison_time = now

            if comparison_time.tzinfo is None:
                comparison_time = comparison_time.replace(
                    tzinfo=timezone.utc
                )

            age = (
                comparison_time - latest_time
            ).total_seconds() / 60

            if 0 <= age <= STALE_AFTER_MINUTES:
                real_info = describe_real_position(
                    history,
                    destination_lat,
                    destination_lon,
                    now,
                )

        info = real_info

        # Use simulation when no recent real GPS position exists.
        if info is None:
            info = simulate_vehicle(
                vehicle_id,
                now,
                destination_lat,
                destination_lon,
            )

        if info is None:
            info = {
                "location_available": False,
                "latitude": None,
                "longitude": None,
                "recorded_at": None,
                "stale": True,
                "age_minutes": None,
                "distance_km": None,
                "direction": "no_location",
                "eta_minutes": None,
                "speed_kmh": None,
                "is_simulated": False,
            }

        result.append({
            "vehicle_id": vehicle_id,
            "registration_number": vehicle["registration_number"],
            "vehicle_status": vehicle["vehicle_status"],
            "route_name": vehicle["route_name"],
            "destination": vehicle["destination"],
            "destination_latitude": destination_lat,
            "destination_longitude": destination_lon,
            **info,
        })

    station = conn.execute(
        """
        SELECT
            station_id,
            station_name,
            latitude,
            longitude
        FROM stations
        WHERE is_active
        ORDER BY station_id
        LIMIT 1
        """
    ).fetchone()

    if station:
        station = {
            **station,
            "latitude": _f(station["latitude"]),
            "longitude": _f(station["longitude"]),
        }

    return {
        "vehicles": result,
        "station": station,
        "server_time": now,
    }


@router.get("/destinations")
def destinations(conn=Depends(get_conn, scope="function")):
    """Return destinations and their coordinates."""

    rows = conn.execute(
        """
        SELECT
            destination_id,
            destination_name,
            latitude,
            longitude
        FROM destinations
        ORDER BY destination_name
        """
    ).fetchall()

    return [
        {
            **row,
            "latitude": _f(row["latitude"]),
            "longitude": _f(row["longitude"]),
        }
        for row in rows
    ]


@router.post("/position", status_code=201)
def report_position(
    body: PositionIn,
    staff=Depends(current_staff),
    conn=Depends(get_conn, scope="function"),
):
    """Record an actual GPS position reported by authenticated staff."""

    if not conn.execute(
        "SELECT 1 FROM vehicles WHERE vehicle_id = %s",
        (body.vehicle_id,),
    ).fetchone():
        raise ApiError(404, "Vehicle not found")

    when = body.recorded_at

    if when is not None:
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)

        if when > datetime.now(timezone.utc) + timedelta(minutes=2):
            raise ApiError(422, "recorded_at cannot be in the future")

    row = conn.execute(
        """
        INSERT INTO vehicle_positions
            (vehicle_id, latitude, longitude, speed_kmh, recorded_at, recorded_by)
        VALUES
            (%s, %s, %s, %s,
             COALESCE(%s::timestamptz, CURRENT_TIMESTAMP), %s)
        RETURNING position_id, recorded_at
        """,
        (
            body.vehicle_id,
            body.latitude,
            body.longitude,
            body.speed_kmh,
            when,
            staff["staff_id"],
        ),
    ).fetchone()

    return {"ok": True, **row}


@router.put("/destinations/{destination_id}/location")
def set_destination_location(
    destination_id: int,
    body: LocationIn,
    staff=Depends(require_manager),
    conn=Depends(get_conn, scope="function"),
):
    """Update a destination's coordinates."""

    row = conn.execute(
        """
        UPDATE destinations
        SET latitude = %s, longitude = %s
        WHERE destination_id = %s
        RETURNING
            destination_id,
            destination_name,
            latitude,
            longitude
        """,
        (body.latitude, body.longitude, destination_id),
    ).fetchone()

    if not row:
        raise ApiError(404, "Destination not found")

    audit(
        conn,
        staff["staff_id"],
        "DESTINATION_LOCATION_SET",
        "destinations",
        destination_id,
        {
            "latitude": body.latitude,
            "longitude": body.longitude,
        },
    )

    return {
        **row,
        "latitude": _f(row["latitude"]),
        "longitude": _f(row["longitude"]),
    }
