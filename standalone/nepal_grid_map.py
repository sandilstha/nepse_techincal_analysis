#!/usr/bin/env python3
"""Nepal transmission-line map - standalone scraper + map builder.

One script, pure standard library (Python 3.8+), no `pip install`.

What it collects
----------------
1. OpenStreetMap power grid for Nepal via the Overpass API
     - power=line / minor_line / cable      -> nepal-osm-grid.json   (LineStrings)
     - power=substation                     -> nepal-substations.json (Points)
     - power=plant                          -> nepal-powerplants.json (Points)
2. NEA daily "Energy Details" panel (https://nea.org.np/en)
                                            -> nea-energy.json
3. (optional, --dcs) NEA Distribution Centres, geocoded with Nominatim
   (or Google Places if GOOGLE_MAPS_API_KEY is set)
                                            -> nepal-dcs.json

What it produces
----------------
All JSON files above (same schemas the React app in this repo reads from
public/data/), plus `map.html`: a self-contained Leaflet map with every layer
embedded, so it opens straight from disk - no server, no build step.

If a source fails (site down, Overpass busy) the previous file in the output
folder is reused, so the map always builds from the best data available.

Usage
-----
    python nepal_grid_map.py                    # -> ./nepal_grid_output/
    python nepal_grid_map.py -o out --dcs       # also scrape + geocode DCS offices (~3-5 min first run)
    python nepal_grid_map.py --map-only         # rebuild map.html from existing JSON, no network
"""

from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

USER_AGENT = "NepalGridMap/1.0 (standalone educational GIS script)"

OVERPASS_ENDPOINTS = [
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
    "https://overpass.private.coffee/api/interpreter",
]

# One request for all three OSM layers (kinder to the Overpass servers).
OVERPASS_QUERY = """
[out:json][timeout:240];
area["ISO3166-1"="NP"][admin_level=2]->.np;
way["power"~"^(line|minor_line|cable)$"](area.np)->.lines;
nwr["power"="substation"](area.np)->.subs;
nwr["power"="plant"](area.np)->.plants;
.lines out tags geom;
.subs out tags center;
.plants out tags center;
"""

NEA_URL = "https://nea.org.np/en"
DCS_LIST_URL = "https://nea.org.np/en/contact-information-of-dcs"
NOMINATIM_URL = "https://nominatim.openstreetmap.org/search"
GOOGLE_PLACES_URL = "https://places.googleapis.com/v1/places:searchText"

FILES = {
    "lines": "nepal-osm-grid.json",
    "substations": "nepal-substations.json",
    "plants": "nepal-powerplants.json",
    "energy": "nea-energy.json",
    "dcs": "nepal-dcs.json",
    "map": "map.html",
}


def log(msg: str) -> None:
    print(msg, flush=True)


def warn(msg: str) -> None:
    print(f"[warn] {msg}", file=sys.stderr, flush=True)


# =========================================================================== #
# HTTP
# =========================================================================== #
def http_request(
    url: str,
    *,
    data: Optional[bytes] = None,
    headers: Optional[Dict[str, str]] = None,
    timeout: float = 30,
    retries: int = 3,
) -> str:
    """GET (or POST when `data` is given) with retry on network errors, 429 and 5xx."""
    hdrs = {"User-Agent": USER_AGENT}
    hdrs.update(headers or {})
    last: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            req = urllib.request.Request(url, data=data, headers=hdrs)
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                charset = resp.headers.get_content_charset() or "utf-8"
                return resp.read().decode(charset, errors="replace")
        except urllib.error.HTTPError as exc:
            if exc.code != 429 and exc.code < 500:
                raise
            last = exc
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last = exc
        if attempt < retries:
            wait = 5 * attempt
            warn(f"{url} attempt {attempt} failed ({last}); retrying in {wait}s")
            time.sleep(wait)
    raise RuntimeError(f"request to {url} failed after {retries} attempts: {last}")


def write_json_atomic(data: Any, path: Path, indent: Optional[int] = 2) -> None:
    """Write via temp file + rename so a crash never leaves a broken file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, indent=indent, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def read_json(path: Path) -> Optional[Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


# =========================================================================== #
# 1. OpenStreetMap grid (Overpass)
# =========================================================================== #
def fetch_overpass(timeout: float) -> Dict[str, Any]:
    body = urllib.parse.urlencode({"data": OVERPASS_QUERY}).encode()
    last: Optional[Exception] = None
    for endpoint in OVERPASS_ENDPOINTS:
        log(f"  querying {endpoint} (can take 1-3 min)...")
        try:
            text = http_request(endpoint, data=body, timeout=timeout, retries=2)
            result = json.loads(text)
            if "elements" not in result:
                raise RuntimeError("Overpass response has no 'elements'")
            if result.get("remark") and "error" in result["remark"].lower():
                raise RuntimeError(f"Overpass error: {result['remark']}")
            return result
        except Exception as exc:  # try next mirror
            warn(f"Overpass endpoint failed: {exc}")
            last = exc
    raise RuntimeError(f"all Overpass endpoints failed: {last}")


def osm_to_geojson(result: Dict[str, Any]) -> Dict[str, Dict[str, Any]]:
    """Split one Overpass response into lines / substations / plants GeoJSON."""
    stamp = (result.get("osm3s") or {}).get("timestamp_osm_base", "")
    meta = {
        "generator": "overpass",
        "copyright": "The data included in this document is from www.openstreetmap.org. "
                     "The data is made available under ODbL.",
        "timestamp": stamp,
    }
    lines: List[Dict[str, Any]] = []
    subs: List[Dict[str, Any]] = []
    plants: List[Dict[str, Any]] = []

    for el in result["elements"]:
        tags = el.get("tags") or {}
        power = tags.get("power")
        osm_id = f"{el['type']}/{el['id']}"
        props = {"@id": osm_id, **tags}

        if power in ("line", "minor_line", "cable") and el["type"] == "way":
            coords = [[round(p["lon"], 6), round(p["lat"], 6)]
                      for p in el.get("geometry") or [] if p]
            if len(coords) < 2:
                continue
            lines.append({"type": "Feature", "id": osm_id, "properties": props,
                          "geometry": {"type": "LineString", "coordinates": coords}})
        elif power in ("substation", "plant"):
            if el["type"] == "node":
                lat, lon = el.get("lat"), el.get("lon")
            else:
                center = el.get("center") or {}
                lat, lon = center.get("lat"), center.get("lon")
            if lat is None or lon is None:
                continue
            feat = {"type": "Feature", "id": osm_id, "properties": props,
                    "geometry": {"type": "Point", "coordinates": [round(lon, 6), round(lat, 6)]}}
            (subs if power == "substation" else plants).append(feat)

    return {
        "lines": {"type": "FeatureCollection", **meta, "features": lines},
        "substations": {"type": "FeatureCollection", **meta, "features": subs},
        "plants": {"type": "FeatureCollection", **meta, "features": plants},
    }


# =========================================================================== #
# Small HTML helpers (stdlib html.parser)
# =========================================================================== #
class EnergyDetailsParser(HTMLParser):
    """Collects span texts of each direct child <div> of the first
    `div.grid-3x3` that follows a heading containing 'Energy Details'."""

    HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.div_depth = 0
        self._htag: Optional[str] = None
        self._htext: List[str] = []
        self.found_heading = False
        self._grid_depth: Optional[int] = None
        self.found_grid = False
        self.done = False
        self._cell_cls: Optional[List[str]] = None
        self._cell_spans: List[str] = []
        self._span: Optional[List[str]] = None
        self.cells: List[Tuple[List[str], List[str]]] = []

    def handle_starttag(self, tag, attrs):
        if self.done:
            return
        cls = (dict(attrs).get("class") or "").split()
        if not self.found_heading and tag in self.HEADINGS:
            self._htag, self._htext = tag, []
            return
        if tag == "div":
            self.div_depth += 1
            if self.found_heading and self._grid_depth is None and "grid-3x3" in cls:
                self._grid_depth = self.div_depth
                self.found_grid = True
            elif self._grid_depth is not None and self.div_depth == self._grid_depth + 1:
                self._cell_cls, self._cell_spans = cls, []
        elif tag == "span" and self._cell_cls is not None:
            self._span = []

    def handle_endtag(self, tag):
        if self.done:
            return
        if tag == self._htag:
            if re.search(r"energy\s+details", " ".join("".join(self._htext).split()), re.I):
                self.found_heading = True
            self._htag = None
            return
        if tag == "span" and self._span is not None:
            self._cell_spans.append(" ".join("".join(self._span).split()))
            self._span = None
        elif tag == "div":
            if self._cell_cls is not None and self.div_depth == (self._grid_depth or 0) + 1:
                self.cells.append((self._cell_cls, self._cell_spans))
                self._cell_cls = None
            elif self._grid_depth is not None and self.div_depth == self._grid_depth:
                self.done = True
            self.div_depth -= 1

    def handle_data(self, data):
        if self._htag is not None:
            self._htext.append(data)
        if self._span is not None:
            self._span.append(data)


class TableRowsParser(HTMLParser):
    """Returns every <tr> inside a <tbody> as a list of cells: (text, first_href)."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.in_tbody = 0
        self.row: Optional[List[Tuple[str, Optional[str]]]] = None
        self.cell: Optional[List[str]] = None
        self.href: Optional[str] = None
        self.rows: List[List[Tuple[str, Optional[str]]]] = []

    def handle_starttag(self, tag, attrs):
        if tag == "tbody":
            self.in_tbody += 1
        elif not self.in_tbody:
            return
        elif tag == "tr":
            self.row = []
        elif tag in ("td", "th") and self.row is not None:
            self.cell, self.href = [], None
        elif tag == "a" and self.cell is not None and self.href is None:
            self.href = dict(attrs).get("href")
        elif tag == "br" and self.cell is not None:
            self.cell.append(" ")

    def handle_endtag(self, tag):
        if tag == "tbody":
            self.in_tbody = max(0, self.in_tbody - 1)
        elif tag in ("td", "th") and self.cell is not None and self.row is not None:
            self.row.append((" ".join("".join(self.cell).split()), self.href))
            self.cell = None
        elif tag == "tr" and self.row is not None:
            self.rows.append(self.row)
            self.row = None

    def handle_data(self, data):
        if self.cell is not None:
            self.cell.append(data)


# =========================================================================== #
# 2. NEA Energy Details
# =========================================================================== #
ENERGY_LABEL_TO_KEY = {
    "NEA": "nea_mwh",
    "NEA Subsidiary Companies": "nea_subsidiary_mwh",
    "IPP": "ipp_mwh",
    "Import": "import_mwh",
    "Export": "export_mwh",
    "Interruption": "interruption_mwh",
    "Total Energy Demand": "total_energy_demand_mwh",
    "National Energy Demand": "national_energy_demand_mwh",
    "Total Peak Demand": "total_peak_demand_mw",
    "National Peak Demand": "national_peak_demand_mw",
}


def scrape_nea_energy(timeout: float) -> Dict[str, Any]:
    html = http_request(NEA_URL, timeout=timeout,
                        headers={"Accept": "text/html,application/xhtml+xml"})
    p = EnergyDetailsParser()
    p.feed(html)
    p.close()
    if not p.found_heading:
        raise RuntimeError("'Energy Details' heading not found - NEA page layout changed?")
    if not p.found_grid:
        raise RuntimeError("'grid-3x3' container not found under Energy Details")

    metrics: Dict[str, float] = {}
    items: List[Dict[str, Any]] = []
    for cls, spans in p.cells:
        if "invisible" in cls or len(spans) < 2:
            continue
        display, label = spans[0], spans[1]
        if not label or label.lower() == "empty":
            continue
        m = re.match(r"^([\d,]+(?:\.\d+)?)\s*([A-Za-z]+)?", display)
        value = float(m.group(1).replace(",", "")) if m else None
        unit = (m.group(2) or "") if m else ""
        items.append({"label": label, "display": display, "value": value, "unit": unit})
        key = ENERGY_LABEL_TO_KEY.get(label)
        if key is None:
            warn(f"unknown NEA energy label {label!r} (kept in 'items' only)")
        elif value is not None:
            metrics[key] = value
    if not metrics:
        raise RuntimeError("parsed zero metrics from the Energy Details grid")
    return {"source": NEA_URL, "scraped_at": datetime.now(timezone.utc).isoformat(),
            "metrics": metrics, "items": items}


# =========================================================================== #
# 3. NEA Distribution Centres (optional)
# =========================================================================== #
PLACE_ALIASES = {
    "illam": "Ilam", "khadbari": "Khandbari", "terathum": "Terhathum",
    "udayapur": "Gaighat, Udayapur", "gauradaha": "Gauradaha, Jhapa",
    "belbari": "Belbari, Morang", "urlabari": "Urlabari, Morang", "rangeli": "Rangeli, Morang",
    "anarmani": "Birtamod, Jhapa", "dhulabari": "Dhulabari, Jhapa", "duhabi": "Duhabi, Sunsari",
    "inaruwa": "Inaruwa, Sunsari", "solukhumbu": "Salleri, Solukhumbu",
    "panchthar": "Phidim, Panchthar", "okhaldhunga": "Okhaldhunga", "diktel": "Diktel, Khotang",
    "attaria": "Attariya, Kailali", "attariya": "Attariya, Kailali",
    "yadukuha": "Yadukuha, Dhanusha", "bode barsaien": "Bodebarsain, Saptari",
    "simrangadh": "Simraungadh, Bara", "hetauda grid": "Hetauda, Makwanpur",
    "hetauda central store": "Hetauda, Makwanpur", "sindhupalchowk dcs": "Chautara, Sindhupalchok",
    "central meter testing lab": "Kathmandu", "kharipati store bhaktapur": "Kharipati, Bhaktapur",
    "gamgad": "Gamgadhi, Mugu", "heldung": "Simikot, Humla",
}


def clean_place_query(office: str) -> str:
    name = office.strip()
    if "," in name and ("Provincial" in name or "Division" in name):
        name = name.split(",")[-1].strip()
    name = re.sub(r"\b(Distribution\s+Cent(?:er|re)|Provincial\s+Office|Division\s+Office|"
                  r"Branch|Sub-?Branch|Office)\b", "", name, flags=re.I)
    name = re.sub(r"\s+", " ", name).strip(" ,.-")
    return f"{PLACE_ALIASES.get(name.lower(), name)}, Nepal"


def scrape_dcs(out_dir: Path, timeout: float) -> Dict[str, Any]:
    api_key = os.environ.get("GOOGLE_MAPS_API_KEY", "").strip()
    cache_path = out_dir / ".geocode_cache.json"
    cache: Dict[str, Any] = read_json(cache_path) or {}

    def nominatim(query: str) -> Optional[Tuple[float, float, str]]:
        key = f"nominatim:{query}"
        if key not in cache:
            time.sleep(1.1)  # Nominatim usage policy: max 1 request/second
            url = NOMINATIM_URL + "?" + urllib.parse.urlencode(
                {"q": query, "countrycodes": "np", "format": "json", "limit": 1})
            res = json.loads(http_request(url, timeout=timeout))
            cache[key] = [float(res[0]["lon"]), float(res[0]["lat"]), ""] if res else None
        return tuple(cache[key]) if cache[key] else None  # type: ignore[return-value]

    def google(office: str) -> Optional[Tuple[float, float, str]]:
        query = f"Nepal Electricity Authority {office}, Nepal"
        key = f"google:{query}"
        if key not in cache:
            body = json.dumps({"textQuery": query, "regionCode": "NP", "maxResultCount": 1}).encode()
            try:
                res = json.loads(http_request(GOOGLE_PLACES_URL, data=body, timeout=timeout, headers={
                    "Content-Type": "application/json", "X-Goog-Api-Key": api_key,
                    "X-Goog-FieldMask": "places.formattedAddress,places.location"}))
            except Exception as exc:
                warn(f"Google Places failed for {office}: {exc}")
                return None
            places = res.get("places") or []
            loc = places[0].get("location") if places else None
            cache[key] = ([float(loc["longitude"]), float(loc["latitude"]),
                           places[0].get("formattedAddress", "")] if loc else None)
        return tuple(cache[key]) if cache[key] else None  # type: ignore[return-value]

    lp = TableRowsParser()
    lp.feed(http_request(DCS_LIST_URL, timeout=timeout))
    provinces: List[Tuple[str, str]] = []
    for row in lp.rows:
        if len(row) >= 3 and row[2][1]:
            href = urllib.parse.urljoin(DCS_LIST_URL, row[2][1])
            if "/en/" not in href:
                href = href.replace("nea.org.np/", "nea.org.np/en/")
            provinces.append((row[1][0], href))
    if not provinces:
        raise RuntimeError("no provincial DCS links found - page layout changed?")
    log(f"  {len(provinces)} provincial pages; geocoder: "
        f"{'Google Places + Nominatim fallback' if api_key else 'Nominatim'}")

    features: List[Dict[str, Any]] = []
    unmatched: List[str] = []
    try:
        for prov, url in provinces:
            dp = TableRowsParser()
            dp.feed(http_request(url, timeout=timeout))
            for row in dp.rows:
                if len(row) < 5:
                    continue
                office, chief, phone, email = (c[0] for c in row[1:5])
                query = clean_place_query(office)
                hit, source = None, ""
                if api_key:
                    hit, source = google(office), "google_places"
                if not hit:
                    hit, source = nominatim(query), "nominatim"
                    if not hit and "(" in query:
                        hit = nominatim(re.sub(r"\([^)]*\)", "", query).strip())
                if not hit:
                    unmatched.append(office)
                    continue
                lon, lat, address = hit
                features.append({"type": "Feature", "properties": {
                    "name": office, "province_office": prov, "chief_name": chief,
                    "phone": phone, "email": email,
                    "is_provincial_office": bool(re.search(r"provincial|division", office, re.I)),
                    "address": address, "geocode_source": source, "geocode_query": query,
                }, "geometry": {"type": "Point", "coordinates": [lon, lat]}})
            log(f"    {prov}: {len(features)} located so far")
    finally:
        write_json_atomic(cache, cache_path)
    if unmatched:
        warn(f"{len(unmatched)} DCS offices could not be geocoded: {', '.join(unmatched[:10])}"
             + (" ..." if len(unmatched) > 10 else ""))
    return {"type": "FeatureCollection", "source": DCS_LIST_URL,
            "scraped_at": datetime.now(timezone.utc).isoformat(), "features": features}


# =========================================================================== #
# Stats for the map legend
# =========================================================================== #
def parse_max_kv(raw: Optional[str]) -> Optional[float]:
    if not raw:
        return None
    vals = []
    for part in re.split(r"[;,]", str(raw)):
        try:
            v = float(part.strip())
        except ValueError:
            continue
        if v > 0:
            vals.append(v / 1000.0)
    return max(vals) if vals else None


def voltage_class(kv: Optional[float]) -> str:
    if kv is None:
        return "unknown"
    for k in (400, 220, 132, 66, 33):
        if kv >= k:
            return str(k)
    return "low"


def line_km(coords: List[List[float]]) -> float:
    total = 0.0
    for (lon1, lat1), (lon2, lat2) in zip(coords, coords[1:]):
        p1, p2 = math.radians(lat1), math.radians(lat2)
        dp, dl = p2 - p1, math.radians(lon2 - lon1)
        a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
        total += 6371.0088 * 2 * math.asin(math.sqrt(a))
    return total


def grid_stats(lines: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    km: Dict[str, float] = {}
    count: Dict[str, int] = {}
    for f in (lines or {}).get("features", []):
        if f["properties"].get("power") != "line":
            continue
        cls = voltage_class(parse_max_kv(f["properties"].get("voltage")))
        km[cls] = km.get(cls, 0.0) + line_km(f["geometry"]["coordinates"])
        count[cls] = count.get(cls, 0) + 1
    return {"km_by_class": {k: round(v, 1) for k, v in km.items()}, "count_by_class": count}


# =========================================================================== #
# Map HTML
# =========================================================================== #
MAP_TEMPLATE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Nepal Transmission Grid Map</title>
<link rel="stylesheet" href="https://unpkg.com/leaflet@1.9.4/dist/leaflet.css" crossorigin="">
<style>
  :root { --ink:#0f172a; --muted:#64748b; --line:#e2e8f0; --bg:#ffffff; }
  * { box-sizing:border-box; }
  html, body { margin:0; height:100%; font:13px/1.4 system-ui,-apple-system,"Segoe UI",Roboto,sans-serif; color:var(--ink); }
  header { height:48px; display:flex; align-items:center; gap:12px; padding:0 16px; border-bottom:1px solid var(--line); background:var(--bg); }
  header h1 { font-size:16px; margin:0; font-weight:650; }
  header .sub { color:var(--muted); font-size:12px; }
  #map { position:absolute; top:48px; bottom:0; left:0; right:0; }
  .panel { background:rgba(255,255,255,.96); border-radius:8px; box-shadow:0 1px 4px rgba(0,0,0,.25); padding:10px 12px; max-width:270px; }
  .panel h3 { margin:0 0 6px; font-size:12px; text-transform:uppercase; letter-spacing:.04em; color:var(--muted); }
  .row { display:flex; justify-content:space-between; gap:12px; padding:2px 0; border-bottom:1px solid #f1f5f9; }
  .row:last-child { border-bottom:0; }
  .row b { font-variant-numeric:tabular-nums; font-weight:600; }
  .swatch { display:inline-block; width:22px; height:0; border-top:4px solid; vertical-align:middle; margin-right:6px; }
  .swatch.dash { border-top-style:dashed; border-top-width:2px; }
  .dot { display:inline-block; width:10px; height:10px; border-radius:50%; border:1.5px solid #fff; box-shadow:0 0 0 1px #334155; vertical-align:middle; margin-right:8px; }
  .note { color:var(--muted); font-size:11px; margin-top:6px; }
  .leaflet-popup-content { margin:10px 12px; min-width:220px; }
  .pop h4 { margin:0 0 6px; font-size:13px; }
  .pop .row span { color:var(--muted); }
  .pop a { color:#2563eb; }
  @media (max-width:640px) { .panel.energy { display:none; } header .sub { display:none; } }
</style>
</head>
<body>
<header><h1>Nepal Transmission Grid</h1><span class="sub" id="subtitle"></span></header>
<div id="map"></div>
<script id="map-data" type="application/json">__MAP_DATA__</script>
<script src="https://unpkg.com/leaflet@1.9.4/dist/leaflet.js" crossorigin=""></script>
<script>
(function () {
  const D = JSON.parse(document.getElementById('map-data').textContent);
  const VOLT = [[400,'#e11d48',5,'400 kV'],[220,'#dc2626',4.25,'220 kV'],[132,'#ea580c',3.5,'132 kV'],
                [66,'#8b5cf6',2.75,'66 kV'],[33,'#06b6d4',2,'33 kV']];
  const LOW = {color:'#14b8a6', weight:1.75}, UNKNOWN = {color:'#94a3b8', weight:2};
  const PLANT = {hydro:'#0ea5e9', solar:'#eab308', wind:'#2dd4bf', diesel:'#f97316', oil:'#f97316',
                 biomass:'#65a30d', gas:'#a855f7'};

  const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
  const fmt = n => Number(n).toLocaleString('en-US', {maximumFractionDigits: 1});

  function parseVoltage(raw) {
    if (!raw) return {kv:null, label:'Unknown'};
    const parts = String(raw).split(/[;,]/).map(s => Number(s.trim())).filter(n => !isNaN(n) && n > 0);
    if (!parts.length) return {kv:null, label:String(raw)};
    return {kv: Math.max(...parts) / 1000,
            label: parts.map(v => v >= 1000 ? `${+(v/1000).toFixed(2)} kV` : `${v} V`).join(' / ')};
  }
  function look(kv) {
    if (kv === null) return UNKNOWN;
    for (const [k, color, weight] of VOLT) if (kv >= k) return {color, weight};
    return LOW;
  }
  function popup(title, rows, osmId) {
    const body = rows.filter(r => r[1] !== undefined && r[1] !== null && r[1] !== '')
      .map(([k, v]) => `<div class="row"><span>${esc(k)}</span><b>${esc(v)}</b></div>`).join('');
    const link = osmId ? `<div class="note"><a href="https://www.openstreetmap.org/${esc(osmId)}" target="_blank" rel="noopener">View on OpenStreetMap</a></div>` : '';
    return `<div class="pop"><h4>${esc(title)}</h4>${body}${link}</div>`;
  }

  const map = L.map('map', {preferCanvas: false}).fitBounds([[26.35, 80.05], [30.45, 88.2]]);
  const street = L.tileLayer('https://{s}.tile.openstreetmap.org/{z}/{x}/{y}.png', {
    maxZoom: 19, attribution: '&copy; <a href="https://www.openstreetmap.org/copyright">OpenStreetMap</a> contributors'}).addTo(map);
  const satellite = L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}', {
    maxZoom: 19, maxNativeZoom: 17, attribution: 'Tiles &copy; Esri &mdash; Esri, Maxar, Earthstar Geographics'});

  // ---- grid lines (high voltage drawn last so it sits on top) ----
  function lineLayer(power) {
    const feats = (D.lines?.features || []).filter(f => f.properties.power === power)
      .map(f => ({f, v: parseVoltage(f.properties.voltage)}))
      .sort((a, b) => (a.v.kv ?? -1) - (b.v.kv ?? -1));
    const group = L.featureGroup();
    for (const {f, v} of feats) {
      const p = f.properties, s = look(v.kv), minor = power !== 'line';
      const style = {color: s.color, weight: minor ? Math.min(2, s.weight) : s.weight,
                     opacity: minor ? 0.75 : 0.9, dashArray: minor ? '3 4' : null};
      const layer = L.polyline(f.geometry.coordinates.map(c => [c[1], c[0]]), style);
      const name = p.name || p['name:en'] || `${v.kv ? v.label + ' ' : ''}${power === 'line' ? 'transmission line' : power === 'cable' ? 'cable' : 'distribution line'}`;
      layer.bindPopup(popup(name, [['Voltage', v.label], ['Type', p.power], ['Circuits', p.circuits],
        ['Cables', p.cables], ['Wires', p.wires], ['Operator', p.operator], ['Ref', p.ref]], p['@id']));
      layer.on('mouseover', () => layer.setStyle({weight: style.weight + 3}));
      layer.on('mouseout', () => layer.setStyle({weight: style.weight}));
      group.addLayer(layer);
    }
    return group;
  }
  function pointLayer(fc, styleFn, popupFn) {
    const group = L.featureGroup();
    for (const f of (fc?.features || [])) {
      const [lon, lat] = f.geometry.coordinates;
      group.addLayer(L.circleMarker([lat, lon], styleFn(f.properties)).bindPopup(popupFn(f.properties)));
    }
    return group;
  }

  const transmission = lineLayer('line').addTo(map);
  const distribution = lineLayer('minor_line');
  const cables = lineLayer('cable');
  const substations = pointLayer(D.substations, p => {
      const v = parseVoltage(p.voltage);
      return {radius: v.kv >= 220 ? 6 : 4.5, color: '#fff', weight: 1.5, fillColor: v.kv ? look(v.kv).color : '#334155', fillOpacity: 1};
    }, p => popup(p.name || p['name:en'] || 'Substation', [['Voltage', parseVoltage(p.voltage).label],
      ['Kind', p.substation], ['Operator', p.operator]], p['@id'])).addTo(map);
  const plants = pointLayer(D.plants, p => {
      const src = (p['plant:source'] || '').split(';')[0];
      return {radius: 6, color: '#0f172a', weight: 1, fillColor: PLANT[src] || '#64748b', fillOpacity: 0.9};
    }, p => popup(p.name || p['name:en'] || 'Power plant', [['Source', p['plant:source']],
      ['Output', p['plant:output:electricity']], ['Operator', p.operator], ['Start date', p.start_date]], p['@id'])).addTo(map);
  const dcs = pointLayer(D.dcs, p => ({radius: p.is_provincial_office ? 6 : 4, color: '#fff', weight: 1.5,
      fillColor: '#0d9488', fillOpacity: 1}),
    p => popup(p.name, [['Province office', p.province_office], ['Chief', p.chief_name],
      ['Phone', p.phone], ['Email', p.email], ['Address', p.address]], null));

  const overlays = {};
  overlays[`Transmission lines (${transmission.getLayers().length})`] = transmission;
  overlays[`Distribution lines (${distribution.getLayers().length})`] = distribution;
  if (cables.getLayers().length) overlays[`Underground cables (${cables.getLayers().length})`] = cables;
  overlays[`Substations (${substations.getLayers().length})`] = substations;
  overlays[`Power plants (${plants.getLayers().length})`] = plants;
  if (dcs.getLayers().length) overlays[`NEA distribution centres (${dcs.getLayers().length})`] = dcs;
  L.control.layers({'Street': street, 'Satellite': satellite}, overlays, {collapsed: window.innerWidth < 640}).addTo(map);
  L.control.scale({imperial: false}).addTo(map);

  // ---- legend with km per voltage class ----
  const legend = L.control({position: 'bottomright'});
  legend.onAdd = () => {
    const div = L.DomUtil.create('div', 'panel');
    const km = D.meta.stats.km_by_class || {};
    const rows = VOLT.map(([k, c, , label]) =>
      `<div class="row"><span><i class="swatch" style="border-color:${c}"></i>${label}</span><b>${km[k] ? fmt(km[k]) + ' km' : '&ndash;'}</b></div>`);
    rows.push(`<div class="row"><span><i class="swatch" style="border-color:${LOW.color}"></i>&lt; 33 kV</span><b>${km.low ? fmt(km.low) + ' km' : '&ndash;'}</b></div>`);
    rows.push(`<div class="row"><span><i class="swatch" style="border-color:${UNKNOWN.color}"></i>Unknown</span><b>${km.unknown ? fmt(km.unknown) + ' km' : '&ndash;'}</b></div>`);
    rows.push(`<div class="row"><span><i class="swatch dash" style="border-color:#475569"></i>Distribution</span><b></b></div>`);
    div.innerHTML = `<h3>Line voltage</h3>${rows.join('')}<div class="note">Lengths: OSM power=line only.</div>`;
    L.DomEvent.disableClickPropagation(div);
    return div;
  };
  legend.addTo(map);

  // ---- NEA energy card ----
  if (D.energy && D.energy.items) {
    const card = L.control({position: 'bottomleft'});
    card.onAdd = () => {
      const div = L.DomUtil.create('div', 'panel energy');
      const when = new Date(D.energy.scraped_at);
      div.innerHTML = `<h3>NEA energy details</h3>` +
        D.energy.items.map(i => `<div class="row"><span>${esc(i.label)}</span><b>${esc(i.display)}</b></div>`).join('') +
        `<div class="note">Scraped ${esc(when.toLocaleString())} from <a href="${esc(D.energy.source)}" target="_blank" rel="noopener">nea.org.np</a></div>`;
      L.DomEvent.disableClickPropagation(div);
      return div;
    };
    card.addTo(map);
  }

  document.getElementById('subtitle').textContent =
    `Built ${new Date(D.meta.built_at).toLocaleString()} · OSM data as of ${D.meta.osm_timestamp ? new Date(D.meta.osm_timestamp).toLocaleDateString() : 'n/a'}`;
})();
</script>
</body>
</html>
"""


def build_map(data: Dict[str, Optional[Dict[str, Any]]], path: Path) -> None:
    payload = {
        "lines": data.get("lines"),
        "substations": data.get("substations"),
        "plants": data.get("plants"),
        "dcs": data.get("dcs"),
        "energy": data.get("energy"),
        "meta": {
            "built_at": datetime.now(timezone.utc).isoformat(),
            "osm_timestamp": (data.get("lines") or {}).get("timestamp", ""),
            "stats": grid_stats(data.get("lines")),
        },
    }
    # "</" must not appear raw inside a <script> block; "<\/" is a valid JSON escape.
    blob = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
    html = MAP_TEMPLATE.replace("__MAP_DATA__", blob)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".tmp")
    tmp.write_text(html, encoding="utf-8", newline="\n")
    os.replace(tmp, path)


# =========================================================================== #
# Orchestration
# =========================================================================== #
def run_step(name: str, out: Path, fn: Callable[[], Any]) -> Tuple[Optional[Any], bool]:
    """Run a scraping step; on failure fall back to the previous file in `out`."""
    log(f"\n== {name}")
    try:
        result = fn()
        return result, True
    except Exception as exc:
        warn(f"{name} failed: {exc}")
        previous = read_json(out)
        if previous is not None:
            warn(f"using previous {out.name}")
        return previous, False


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Scrape Nepal grid data and build a standalone map.")
    ap.add_argument("-o", "--out-dir", default="nepal_grid_output",
                    help="output folder (default: ./nepal_grid_output)")
    ap.add_argument("--dcs", action="store_true",
                    help="also scrape + geocode NEA distribution centres (slow first run; cached after)")
    ap.add_argument("--skip-osm", action="store_true", help="don't query Overpass; reuse existing OSM files")
    ap.add_argument("--skip-energy", action="store_true", help="don't scrape NEA energy details")
    ap.add_argument("--map-only", action="store_true", help="no network at all; rebuild map.html from existing JSON")
    ap.add_argument("--timeout", type=float, default=300, help="Overpass timeout in seconds (default 300)")
    args = ap.parse_args(argv)

    out = Path(args.out_dir).resolve()
    out.mkdir(parents=True, exist_ok=True)
    paths = {k: out / v for k, v in FILES.items()}
    data: Dict[str, Optional[Dict[str, Any]]] = {}
    failures: List[str] = []

    # --- OSM grid ---
    if args.map_only or args.skip_osm:
        for k in ("lines", "substations", "plants"):
            data[k] = read_json(paths[k])
    else:
        def osm() -> Dict[str, Dict[str, Any]]:
            layers = osm_to_geojson(fetch_overpass(args.timeout))
            for k, fc in layers.items():
                write_json_atomic(fc, paths[k])
                log(f"  {k:<12} {len(fc['features']):>5} features -> {paths[k].name}")
            return layers
        log("\n== OpenStreetMap grid (Overpass)")
        try:
            data.update(osm())
        except Exception as exc:
            warn(f"OSM grid failed: {exc}")
            failures.append("osm")
            for k in ("lines", "substations", "plants"):
                data[k] = read_json(paths[k])
                if data[k] is not None:
                    warn(f"using previous {paths[k].name}")

    # --- NEA energy ---
    if args.map_only or args.skip_energy:
        data["energy"] = read_json(paths["energy"])
    else:
        def energy() -> Dict[str, Any]:
            e = scrape_nea_energy(timeout=30)
            write_json_atomic(e, paths["energy"])
            for item in e["items"]:
                log(f"  {item['label']:<26} {item['display']}")
            return e
        data["energy"], ok = run_step("NEA energy details", paths["energy"], energy)
        if not ok:
            failures.append("energy")

    # --- NEA DCS (optional) ---
    if args.dcs and not args.map_only:
        def dcs() -> Dict[str, Any]:
            d = scrape_dcs(out, timeout=30)
            write_json_atomic(d, paths["dcs"])
            log(f"  {len(d['features'])} offices -> {paths['dcs'].name}")
            return d
        data["dcs"], ok = run_step("NEA distribution centres", paths["dcs"], dcs)
        if not ok:
            failures.append("dcs")
    else:
        data["dcs"] = read_json(paths["dcs"])  # include if a previous run produced it

    # --- map ---
    if not data.get("lines"):
        print("[error] no transmission-line data available (Overpass failed and no previous file).",
              file=sys.stderr)
        return 1
    build_map(data, paths["map"])
    log(f"\n== Map\n  {paths['map']}  ({paths['map'].stat().st_size / 1e6:.1f} MB, open it in a browser)")

    if failures:
        warn(f"finished with failed steps: {', '.join(failures)} (previous data used where available)")
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
