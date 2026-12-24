"""Nepal transmission grid (lines + substations) from OpenStreetMap, for the hydro map.

One Overpass query returns every ``power=line|cable`` way and ``power=substation`` in Nepal.
We keep only what the map needs - lines with their voltage class, name and circuits
(coordinates rounded to 4 decimals, ~11 m) and substations with name and voltage - and
store it as ``core_analysis/data/power_grid.json``. The Hydropower map loads it from
``/hydro/api/grid/`` as two switchable layers.

OSM voltage tags are in volts ("132000", "400000;220000"); a few lines are tagged in kV
("220"), so values below 1000 are read as kV. Data (c) OpenStreetMap contributors, ODbL.
Refreshed weekly (sync_power_grid); the grid changes slowly.
"""
from __future__ import annotations

import json
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path

import requests

DATA_PATH = Path(__file__).resolve().parent.parent / "data" / "power_grid.json"
OVERPASS_ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
]
OVERPASS_QUERY = """
[out:json][timeout:240];
area["ISO3166-1"="NP"][admin_level=2]->.np;
way["power"~"^(line|cable)$"](area.np)->.lines;
nwr["power"="substation"](area.np)->.subs;
.lines out tags geom;
.subs out tags center;
"""
HEADERS = {"User-Agent": "NEPSE analytics desk (weekly power-grid map refresh)"}
CLASSES = (400, 220, 132, 66, 33)
COPYRIGHT = "Grid data (c) OpenStreetMap contributors, ODbL"


def max_kv(raw) -> float | None:
    """'400000;220000' -> 400.0; '220' (already kV) -> 220.0; junk -> None."""
    vals = []
    for part in re.split(r"[;,/]", str(raw or "")):
        try:
            v = float(part.strip())
        except ValueError:
            continue
        if v > 0:
            vals.append(v / 1000.0 if v >= 1000 else v)
    return max(vals) if vals else None


def voltage_class(kv: float | None) -> str:
    if kv is None:
        return "unknown"
    for k in CLASSES:
        if kv >= k * 0.95:
            return str(k)
    return "low"


def line_km(coords) -> float:
    total = 0.0
    for (lon1, lat1), (lon2, lat2) in zip(coords, coords[1:]):
        p1, p2 = math.radians(lat1), math.radians(lat2)
        a = (math.sin((p2 - p1) / 2) ** 2
             + math.cos(p1) * math.cos(p2) * math.sin(math.radians(lon2 - lon1) / 2) ** 2)
        total += 6371.0088 * 2 * math.asin(math.sqrt(a))
    return total


def _name(tags: dict) -> str:
    return (tags.get("name:en") or tags.get("name") or "").strip()


def build(lines_fc: dict, subs_fc: dict, timestamp: str = "") -> dict:
    """Compact map payload from OSM GeoJSON (the standalone script's files or our own fetch)."""
    lines, km = [], {}
    for f in lines_fc.get("features", []):
        p = f.get("properties") or {}
        g = f.get("geometry") or {}
        if p.get("power") not in ("line", "cable") or g.get("type") != "LineString":
            continue
        coords = [[round(x, 4), round(y, 4)] for x, y in g.get("coordinates", [])]
        coords = [c for i, c in enumerate(coords) if i == 0 or c != coords[i - 1]]
        if len(coords) < 2:
            continue
        kv = max_kv(p.get("voltage"))
        cls = voltage_class(kv)
        length = line_km(coords)
        km[cls] = km.get(cls, 0.0) + length
        lines.append({"type": "Feature",
                      "properties": {"kv": kv, "cls": cls, "name": _name(p), "circuits": p.get("circuits", ""),
                                     "km": round(length, 1), "osm": p.get("@id", "")},
                      "geometry": {"type": "LineString", "coordinates": coords}})
    subs = []
    for f in subs_fc.get("features", []):
        p = f.get("properties") or {}
        g = f.get("geometry") or {}
        if g.get("type") != "Point":
            continue
        kv = max_kv(p.get("voltage"))
        x, y = g["coordinates"][:2]
        subs.append({"type": "Feature",
                     "properties": {"name": _name(p), "kv": kv, "cls": voltage_class(kv),
                                    "operator": (p.get("operator") or "").strip(), "osm": p.get("@id", "")},
                     "geometry": {"type": "Point", "coordinates": [round(x, 5), round(y, 5)]}})
    return {
        "source": "OpenStreetMap (Overpass)", "copyright": COPYRIGHT,
        "osm_timestamp": timestamp or lines_fc.get("timestamp", ""),
        "built_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "lines": {"type": "FeatureCollection", "features": lines},
        "substations": {"type": "FeatureCollection", "features": subs},
        "stats": {"lines": len(lines), "substations": len(subs),
                  "km": {k: round(v) for k, v in sorted(km.items())}},
    }


def from_overpass(result: dict) -> dict:
    """Split one Overpass JSON response into lines / substations GeoJSON, then build()."""
    lines, subs = [], []
    for el in result.get("elements", []):
        tags = el.get("tags") or {}
        props = {"@id": f"{el['type']}/{el['id']}", **tags}
        if tags.get("power") in ("line", "cable") and el["type"] == "way":
            coords = [[p["lon"], p["lat"]] for p in el.get("geometry") or [] if p]
            if len(coords) >= 2:
                lines.append({"type": "Feature", "properties": props,
                              "geometry": {"type": "LineString", "coordinates": coords}})
        elif tags.get("power") == "substation":
            c = el if el["type"] == "node" else (el.get("center") or {})
            if c.get("lat") is not None and c.get("lon") is not None:
                subs.append({"type": "Feature", "properties": props,
                             "geometry": {"type": "Point", "coordinates": [c["lon"], c["lat"]]}})
    stamp = (result.get("osm3s") or {}).get("timestamp_osm_base", "")
    return build({"features": lines}, {"features": subs}, stamp)


def fetch_overpass(timeout: int = 300) -> dict:
    last = None
    for url in OVERPASS_ENDPOINTS:
        try:
            r = requests.post(url, data={"data": OVERPASS_QUERY}, headers=HEADERS, timeout=timeout)
            r.raise_for_status()
            res = r.json()
            if "elements" not in res:
                raise ValueError("Overpass response has no 'elements'")
            return res
        except Exception as e:  # try the next mirror
            last = e
    raise RuntimeError(f"all Overpass mirrors failed: {last}")


def save(payload: dict, path: Path = DATA_PATH) -> Path:
    """Atomic write; refuses an empty grid so a bad run never wipes the map."""
    if not payload["lines"]["features"]:
        raise ValueError("no power lines in the data - refusing to overwrite the grid file")
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(payload, separators=(",", ":"), ensure_ascii=False), encoding="utf-8")
    os.replace(tmp, path)
    return path


def import_dir(directory: str) -> dict:
    """Build from the standalone script's output folder (nepal-osm-grid.json + nepal-substations.json)."""
    d = Path(directory)
    lines = json.loads((d / "nepal-osm-grid.json").read_text(encoding="utf-8"))
    subs = json.loads((d / "nepal-substations.json").read_text(encoding="utf-8"))
    return build(lines, subs)


_cache = {"mtime": None, "data": None}


def load() -> dict | None:
    """The stored grid payload (re-read only when the file changes)."""
    try:
        mtime = DATA_PATH.stat().st_mtime
    except OSError:
        return None
    if _cache["mtime"] != mtime:
        _cache["data"] = json.loads(DATA_PATH.read_text(encoding="utf-8"))
        _cache["mtime"] = mtime
    return _cache["data"]
