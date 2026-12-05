"""Small helpers: URL normalisation, domain parsing, geo maths."""

from __future__ import annotations

import math
import re
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import tldextract

# Bundled public-suffix snapshot: no network call at import time.
_extract_domain = tldextract.TLDExtract(suffix_list_urls=())


def clean_whitespace(value: str) -> str:
    return re.sub(r"\s+", " ", (value or "")).strip()


def normalize_url(url: str) -> str:
    """Return an absolute http(s) URL, or '' when the input is unusable."""
    url = clean_whitespace(url)
    if not url:
        return ""
    if url.startswith("//"):
        url = "https:" + url
    elif not re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", url):
        url = "https://" + url
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        return ""
    # Google sometimes ships tracking wrappers as the "website" field.
    if "google.com/url" in parts.netloc + parts.path:
        return ""
    netloc = parts.netloc.lower()
    if netloc.startswith("www."):
        pass  # keep www: some sites redirect poorly without it
    return urlunsplit((parts.scheme, netloc, parts.path or "/", parts.query, ""))


def registrable_domain(url: str) -> str:
    """example.co.uk for https://menu.example.co.uk/contacts."""
    url = normalize_url(url)
    if not url:
        return ""
    parts = urlsplit(url)
    ext = _extract_domain(parts.netloc)
    if not ext.domain or not ext.suffix:
        return parts.netloc.lower()
    return f"{ext.domain}.{ext.suffix}".lower()


def same_site(a: str, b: str) -> bool:
    da, db = registrable_domain(a), registrable_domain(b)
    return bool(da) and da == db


def city_from_query(query: str) -> str:
    """'restaurants in Ocean City, MD' -> 'Ocean City, MD'."""
    match = re.search(r"\b(?:in|near|around)\s+(.+)$", query or "", re.IGNORECASE)
    if match:
        return clean_whitespace(match.group(1))
    parts = [p.strip() for p in (query or "").split(",") if p.strip()]
    if len(parts) > 1:
        # A plain "Ocean City, MD" is already a location.
        return clean_whitespace(query)
    return ""


def unique(items) -> list:
    seen: set = set()
    out = []
    for item in items:
        key = item if isinstance(item, (str, int, float, tuple)) else repr(item)
        if key in seen:
            continue
        seen.add(key)
        out.append(item)
    return out


def slugify(value: str, max_length: int = 60) -> str:
    value = re.sub(r"[^\w\s-]", "", (value or "").lower(), flags=re.UNICODE)
    value = re.sub(r"[\s_-]+", "-", value).strip("-")
    return (value[:max_length].strip("-") or "output")


def ensure_parent(path: str | Path) -> Path:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    return path


# ------------------------------------------------------------------- geography
@dataclass(frozen=True, slots=True)
class Area:
    """Search area in WGS84 degrees.

    Supports both a rectangle (bbox) and an arbitrary polygon drawn on the map.
    For a polygon, ``south/west/north/east`` describe the bounding box, while
    ``points`` contains the actual polygon vertices as ``(lat, lng)`` pairs.
    """

    south: float
    west: float
    north: float
    east: float
    label: str = ""
    points: tuple[tuple[float, float], ...] = ()

    def __post_init__(self) -> None:
        if not (-90 <= self.south <= self.north <= 90):
            raise ValueError("area latitudes must satisfy -90 <= south <= north <= 90")
        if not (-180 <= self.west <= self.east <= 180):
            raise ValueError("area longitudes must satisfy -180 <= west <= east <= 180")
        if self.points and len(self.points) < 3:
            raise ValueError("polygon area must have at least 3 points")

    @property
    def is_polygon(self) -> bool:
        return len(self.points) >= 3

    @property
    def center(self) -> tuple[float, float]:
        if self.is_polygon:
            # Centroid of polygon vertices; good enough for map/search centering.
            lat = sum(p[0] for p in self.points) / len(self.points)
            lng = sum(p[1] for p in self.points) / len(self.points)
            return lat, lng
        return (self.south + self.north) / 2, (self.west + self.east) / 2

    def contains(self, latitude: float, longitude: float) -> bool:
        if not (self.south <= latitude <= self.north and self.west <= longitude <= self.east):
            return False
        if not self.is_polygon:
            return True
        # Ray casting point-in-polygon. Points are (lat, lng).
        inside = False
        pts = self.points
        j = len(pts) - 1
        y = latitude
        x = longitude
        for i in range(len(pts)):
            yi, xi = pts[i]
            yj, xj = pts[j]
            intersects = ((yi > y) != (yj > y)) and (
                x < (xj - xi) * (y - yi) / ((yj - yi) or 1e-12) + xi
            )
            if intersects:
                inside = not inside
            j = i
        return inside

    def polygon(self) -> list[list[float]]:
        """Closed GeoJSON ring in [longitude, latitude] order (Apify requirement)."""
        if self.is_polygon:
            ring = [[lng, lat] for lat, lng in self.points]
            if ring[0] != ring[-1]:
                ring.append(ring[0])
            return ring
        return [
            [self.west, self.south],
            [self.east, self.south],
            [self.east, self.north],
            [self.west, self.north],
            [self.west, self.south],
        ]

    def geojson(self) -> dict:
        return {"type": "Polygon", "coordinates": [self.polygon()]}

    def as_text(self) -> str:
        if self.is_polygon:
            return f"polygon({len(self.points)} pts, bbox {self.south:.6f},{self.west:.6f},{self.north:.6f},{self.east:.6f})"
        return f"{self.south:.6f},{self.west:.6f},{self.north:.6f},{self.east:.6f}"

    def approximate_radius_km(self) -> float:
        lat_km = (self.north - self.south) * 111.0
        lng_km = (self.east - self.west) * 111.0 * math.cos(math.radians(self.center[0]))
        return round(max(lat_km, lng_km) / 2, 1)


def parse_bbox(value: str) -> Area | None:
    """Parse 'south,west,north,east' (min_lat,min_lng,max_lat,max_lng)."""
    if not value:
        return None
    parts = [p.strip() for p in value.replace(";", ",").split(",") if p.strip()]
    if len(parts) != 4:
        raise ValueError(
            "bbox must be four numbers: south,west,north,east "
            "(min_lat,min_lng,max_lat,max_lng)"
        )
    try:
        south, west, north, east = (float(p) for p in parts)
    except ValueError as exc:
        raise ValueError(f"bbox is not numeric: {value!r}") from exc
    return Area(south=south, west=west, north=north, east=east)


def parse_area(value: str | dict | list | None) -> Area | None:
    """Parse area from bbox string, polygon dict, or points list.

    Supported formats:
    - ``"south,west,north,east"`` (legacy bbox)
    - ``{"points": [[lat,lng], ...], "label": "..."}``
    - ``[[lat,lng], ...]``
    """
    if value is None or value == "":
        return None
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.startswith("{") or text.startswith("["):
            import json

            try:
                value = json.loads(text)
            except json.JSONDecodeError:
                return parse_bbox(text)
        else:
            return parse_bbox(text)

    label = ""
    points_raw = value
    if isinstance(value, dict):
        label = str(value.get("label") or "")
        points_raw = value.get("points") or value.get("polygon") or value.get("coordinates")
        if isinstance(points_raw, dict):
            # GeoJSON Polygon {"type":"Polygon","coordinates":[[ [lng,lat], ... ]]}
            coords = points_raw.get("coordinates")
            points_raw = coords[0] if isinstance(coords, list) and coords else coords

    if not isinstance(points_raw, list):
        return None
    points: list[tuple[float, float]] = []
    for item in points_raw:
        if not isinstance(item, (list, tuple)) or len(item) < 2:
            continue
        a, b = float(item[0]), float(item[1])
        # Accept [lat,lng] (UI) and [lng,lat] (GeoJSON-ish) heuristically.
        if abs(a) <= 90 and abs(b) <= 180 and not (abs(a) > 90):
            lat, lng = a, b
        elif abs(a) <= 180 and abs(b) <= 90:
            lat, lng = b, a
        else:
            continue
        points.append((lat, lng))
    if len(points) < 3:
        raise ValueError("polygon area must have at least 3 points")

    lats = [p[0] for p in points]
    lngs = [p[1] for p in points]
    return Area(
        south=min(lats),
        west=min(lngs),
        north=max(lats),
        east=max(lngs),
        label=label,
        points=tuple(points),
    )


_COORD_PATTERNS = (
    re.compile(r"!3d(-?\d+(?:\.\d+)?)!4d(-?\d+(?:\.\d+)?)"),
    re.compile(r"@(-?\d+(?:\.\d+)?),(-?\d+(?:\.\d+)?)"),
)


def coords_from_maps_url(url: str) -> tuple[float, float] | None:
    """Google Maps links carry the point as !3d<lat>!4d<lng> or @<lat>,<lng>."""
    for pattern in _COORD_PATTERNS:
        match = pattern.search(url or "")
        if match:
            try:
                return float(match.group(1)), float(match.group(2))
            except ValueError:
                continue
    return None
