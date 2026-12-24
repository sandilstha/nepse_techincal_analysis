"""Hydropower desk: plant register + monthly energy sales from DoED's
Royalty Management System (http://36.253.137.33/rmsdoed/Core/Home).

DoED publishes, for every plant above 1 MW, the license, promoter company,
capacity, commercial operation date (COD) and license validity, and per month
the energy sold to NEA, the tariff, the amount NEA paid and the royalty. For a
run-of-river hydro company that monthly "amount paid by NEA" *is* its revenue,
weeks before the quarterly report — so it is the most direct fundamental read
on a listed hydro stock.

Layout:
  * parse_* — pure HTML parsers (tested against fixture strings)
  * match_symbols — DoED promoter name -> NEPSE symbol
  * sync — fetch + store (management command ``sync_doed``)
  * plant_metrics / build_hydro_desk — analytics for the desk page
"""
from __future__ import annotations

import difflib
import html as _html
import re
import time
from collections import defaultdict
from datetime import date, timedelta

import requests
from django.core.cache import cache
from django.db import transaction

BASE = "http://36.253.137.33/rmsdoed/Core/Home"
_UA = "Mozilla/5.0 (NEPSE analytics; DoED royalty register reader)"
_TIMEOUT = 60
CACHE_KEY = "hydro_desk_v1"
CACHE_TTL = 6 * 3600

BS_MONTHS = ["", "Baisakh", "Jestha", "Ashadh", "Shrawan", "Bhadra", "Ashwin",
             "Kartik", "Mangsir", "Poush", "Magh", "Falgun", "Chaitra"]
# NEA PPA dry season: Poush–Chaitra (higher tariff, lowest river flow).
DRY_MONTHS = {9, 10, 11, 12}
ROYALTY_STEP_YEARS = 15  # energy royalty 2% -> 10% (capacity Rs100 -> Rs1000/kW)


# ── small helpers ───────────────────────────────────────────────────────────

def _text(fragment: str) -> str:
    t = re.sub(r"<[^>]+>", " ", fragment or "")
    return re.sub(r"\s+", " ", _html.unescape(t)).strip()


def _num(s):
    s = (s or "").replace(",", "").strip()
    if not s:
        return None
    try:
        return float(s)
    except ValueError:
        return None


def _rows(html: str):
    """Yield (raw_cells, text_cells) for every <tr> in the page."""
    for tr in re.findall(r"<tr.*?</tr>", html, re.S):
        raw = re.findall(r"<t[hd][^>]*>(.*?)</t[hd]>", tr, re.S)
        yield raw, [_text(c) for c in raw]


def bs_to_ad(y: int, m: int, d: int = 1) -> date:
    """Approximate BS -> AD (within a few days; BS months are 29–32 days)."""
    return date(y - 57, 4, 13) + timedelta(days=round((m - 1) * 30.44 + (d - 1)))


def parse_bs_date(s: str):
    m = re.match(r"^\s*(\d{4})/(\d{1,2})/(\d{1,2})", s or "")
    return (int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None


# DoED lists a 13th row per fiscal year ("2082/13"): the year-end adjustment (royalty
# corrections, back-billed energy), not a calendar month. It used to fall through the +1
# shift below onto Baishakh and, sharing the (plant, year, month) key, overwrote that real
# month. It is now stored as month 13 of the fiscal year's closing BS year (sync() sets the
# year) and every monthly calculation reads months 1-12 only.
ADJUSTMENT_MONTH = 13


def fy_end_year(fiscal_label: str) -> int:
    """DoED fiscal label ``080/81`` -> the BS year it ends in (2081)."""
    return 2000 + int(str(fiscal_label).split("/")[1])


def label_to_month(label: str):
    """DoED row label ``2082/3`` -> actual (bs_year, bs_month) = label + 1.

    ``YYYY/13`` is the year-end adjustment row -> (YYYY, ADJUSTMENT_MONTH); sync() replaces
    the year with the fiscal year's closing year so each fiscal year gets its own row.
    """
    m = re.match(r"^\s*(\d{4})/(\d{1,2})\s*$", label or "")
    if not m:
        return None
    if int(m.group(2)) == ADJUSTMENT_MONTH:
        return int(m.group(1)), ADJUSTMENT_MONTH
    y, mo = int(m.group(1)), int(m.group(2)) + 1
    if mo > 12:
        y, mo = y + 1, 1
    return y, mo


# ── parsers (pure) ──────────────────────────────────────────────────────────

def parse_plant_list(html: str) -> list[dict]:
    out = []
    for raw, txt in _rows(html):
        if len(raw) < 9 or not txt[0].isdigit():
            continue
        name_cell = raw[2]
        pid = re.search(r"PlantCreate/(\d+)\"[^>]*>(.*?)</a>", name_cell, re.S)
        cid = re.search(r"CompanyCreate/(\d+)\"[^>]*>(.*?)</a>", name_cell, re.S)
        if not pid:
            continue
        cod = parse_bs_date(txt[7])
        out.append({
            "doed_id": int(pid.group(1)),
            "license_no": txt[1],
            "name": _text(pid.group(2)),
            "company_doed_id": int(cid.group(1)) if cid else None,
            "company_name": _text(cid.group(2)) if cid else "",
            "address": txt[3],
            "river": txt[4],
            "capacity_kw": _num(txt[5]),
            "issue_date_bs": txt[6][:10],
            "cod_bs": "%04d/%02d/%02d" % cod if cod else "",
            "validity_bs": txt[8][:10],
        })
    return out


def parse_fiscal_years(html: str) -> list[tuple[int, str]]:
    sel = re.search(r'<select[^>]*name="FiscalId".*?</select>', html, re.S)
    if not sel:
        return []
    opts = re.findall(r'<option[^>]*value="(\d+)"[^>]*>\s*(\d{3}/\d{2})\s*</option>', sel.group(0))
    return sorted(((int(i), lab) for i, lab in opts), key=lambda x: x[1])


_COLS = {
    "metered_kwh": "metered energy",
    "additional_kwh": "additional energy",
    "total_kwh": "total energy generation",
    "rate": "seasional rate",
    "billed": "billed amount",
    "paid": "amount paid by nea",
    "royalty_chargeable": "royalty chargeable",
    "royalty": "royalty amount",
    "remarks": "remarks",
}


def parse_energy(html: str) -> list[dict]:
    """Monthly rows of DoED's Energy Generation Detail page for one plant/FY."""
    idx = None
    out = []
    for _raw, txt in _rows(html):
        low = [t.lower() for t in txt]
        if idx is None and "year month" in low:
            idx = {k: next((i for i, h in enumerate(low) if h.startswith(v)), None) for k, v in _COLS.items()}
            continue
        if idx is None or len(txt) < 6 or not txt[0].isdigit():
            continue
        ym = label_to_month(txt[1])
        if not ym:
            continue

        def g(k):
            i = idx.get(k)
            return txt[i] if i is not None and i < len(txt) else ""

        paid, billed = _num(g("paid")), _num(g("billed"))
        out.append({
            "doed_label": txt[1],
            "bs_year": ym[0], "bs_month": ym[1],
            "metered_kwh": _num(g("metered_kwh")),
            "additional_kwh": _num(g("additional_kwh")),
            "total_kwh": _num(g("total_kwh")),
            "rate": _num(g("rate")),
            "revenue": paid if paid is not None else billed,
            "royalty_chargeable": _num(g("royalty_chargeable")),
            "royalty": _num(g("royalty")),
            "remarks": g("remarks")[:255],
        })
    return out


def parse_royalty_plantwise(html: str) -> list[dict]:
    """Rows of DoED's RoyaltyReceivedPlantWise page (one fiscal year).

    Each row links to the plant's energy page (``PlantId=195``), which gives
    the DoED plant id exactly. Amounts are in rupees.
    """
    out = []
    for raw, txt in _rows(html):
        if len(txt) < 6 or not txt[0].isdigit():
            continue
        pid = re.search(r"PlantId=(\d+)", " ".join(raw))
        if not pid:
            continue
        out.append({"doed_id": int(pid.group(1)), "prev_balance": _num(txt[2]), "receivable": _num(txt[3]),
                    "received": _num(txt[4]), "due": _num(txt[5])})
    return out


# A completed year's royalty counts as in arrears when more than half of it is
# still unpaid and the unpaid amount is material.
ARREARS_SHARE = 0.5
ARREARS_MIN_RS = 1_000_000


def royalty_arrears(years: dict, completed_fy: str):
    """Royalty position for the last completed fiscal year.

    ``years`` maps fiscal-year label -> dict(receivable, received, due) summed
    over a company's (or one plant's) plants. Returns a dict with the paid
    share and unpaid amount, or None when there is no completed-year record.
    """
    y = years.get(completed_fy)
    if not y or not y.get("receivable"):
        return None
    rec, got, due = y["receivable"], y.get("received") or 0.0, y.get("due") or 0.0
    return {
        "fy": completed_fy,
        "paid_pct": round(min(got / rec, 9.99) * 100, 0),
        "due_m": round(max(due, 0.0) / 1e6, 2),
        "arrears": due > ARREARS_SHARE * rec and due >= ARREARS_MIN_RS,
    }


# ── DoED promoter -> NEPSE symbol ───────────────────────────────────────────

_STOP = {"ltd", "limited", "pvt", "p", "private", "company", "compant", "co", "the", "and",
         "plc", "inc", "public"}
_GENERIC = {"hydropower", "power", "energy", "development", "developer", "developers",
            "hydroelectric", "urja", "electric", "electricity", "project", "projects", "nepal",
            "construction", "general", "bikas"}
# DoED promoter name (lower-case) -> NEPSE symbol, for names spelled too
# differently to match safely. "" pins a promoter as NOT listed (blocks a
# look-alike listing from being guessed).
OVERRIDES: dict[str, str] = {
    "supermai hydropower pvt.ltd.": "SMH",
    "surya kund hydro electric pvt. ltd.": "SKHEL",
    "ruru jalbidyut pariyojana pvt. ltd": "RURU",
    "panchthar power company pvt. ltd.": "PPCL",
    "nyadi group (p) ltd.": "NGPL",               # Ngadi Group Power
    "upper mailung khola hydropower limited,": "MMKJL",  # Mathillo (= Upper) Mailun Khola
    "chirkhuwa hydropower company pvt td": "CKHL",
    "shiva sri hydropower pvt. ltd": "SSHL",
    "ridi hydro power development company limited": "",  # not RIDI (Ridi Power Company)
    "sanima hydropower company limited": "",
    "myagdi hydropower limited": "",
    "madme khola hydropower ltd.": "",
}


def _norm_tokens(name: str) -> list[str]:
    s = (name or "").lower().replace("'", "")
    s = re.sub(r"hydro\s*-?\s*power|hydropwer|hydopower|hydel", "hydropower", s)
    s = re.sub(r"jal\s*-?\s*a?\s*[bv]idh?yut", "hydropower", s)
    s = re.sub(r"hydro\s*-?\s*electric(ity)?", "hydropower", s)
    s = re.sub(r"\s+khola\b", "khola", s)          # "Daram Khola" == "Daramkhola"
    s = re.sub(r"[^a-z0-9]+", " ", s)
    syn = {"hp": "hydropower", "hydro": "hydropower", "dev": "development", "devt": "development",
           "developers": "developer", "pwr": "power", "bikash": "bikas"}
    toks = [syn.get(t, t) for t in s.split()]
    return [t for t in toks if t not in _STOP]


def match_symbols(doed_names, profiles) -> dict[str, str]:
    """Map DoED promoter names to NEPSE symbols.

    ``profiles`` is an iterable of (symbol, security_name). A name matches when
    its normalised tokens equal a listing's, or when the distinctive tokens
    (generic words like "hydropower"/"energy" removed) are equal and unique, or
    when the normalised strings are near-identical (difflib ratio >= 0.9).
    Ambiguous names are left unmatched rather than guessed.
    """
    profs = [(sym, _norm_tokens(nm)) for sym, nm in profiles if "promoter" not in (nm or "").lower()]
    exact = defaultdict(set)
    core = defaultdict(set)
    for sym, toks in profs:
        exact[" ".join(sorted(toks))].add(sym)
        c = " ".join(sorted(t for t in toks if t not in _GENERIC))
        if c:
            core[c].add(sym)
    out = {}
    for name in doed_names:
        if not name:
            continue
        if name.strip().lower() in OVERRIDES:
            if OVERRIDES[name.strip().lower()]:
                out[name] = OVERRIDES[name.strip().lower()]
            continue
        toks = _norm_tokens(name)
        key = " ".join(sorted(toks))
        if len(exact.get(key, ())) == 1:
            out[name] = next(iter(exact[key]))
            continue
        c = " ".join(sorted(t for t in toks if t not in _GENERIC))
        if c and len(core.get(c, ())) == 1:
            out[name] = next(iter(core[c]))
            continue
        # Fuzzy last resort, for typos ("Chirkhuwa" vs "Chirkhwa"). The whole name
        # must be near-identical AND its distinctive part too, so "Myagdi
        # Hydropower" can never land on "Nyadi Hydropower" on the shared words.
        best, best_r, best_c = None, 0.0, ""
        for sym, ptoks in profs:
            r = difflib.SequenceMatcher(None, key, " ".join(sorted(ptoks))).ratio()
            if r > best_r:
                best, best_r = sym, r
                best_c = " ".join(sorted(t for t in ptoks if t not in _GENERIC))
        if best and best_r >= 0.9 and c and best_c and \
                difflib.SequenceMatcher(None, c, best_c).ratio() >= 0.85:
            out[name] = best
    return out


def _hydro_profiles():
    from core_analysis.models import CompanyProfile
    return list(CompanyProfile.objects.filter(sector_name__iexact="Hydro Power")
                .values_list("symbol", "security_name"))


# ── plant locations ─────────────────────────────────────────────────────────

NEPAL_BBOX = (26.3, 30.5, 80.0, 88.25)   # lat min/max, lon min/max
# DoED district spellings -> the 2017 boundary file's names.
_DISTRICT_ALIASES = {
    "kavre": "Kabhrepalanchok", "kavrepalanchok": "Kabhrepalanchok", "kabhre": "Kabhrepalanchok",
    "chitwan": "Chitawan", "tanahun": "Tanahu", "makwanpur": "Makawanpur", "dhanusa": "Dhanusha",
    "tehrathum": "Terhathum", "sindhupalchowk": "Sindhupalchok", "nawalparasi": "Nawalparasi East",
    "nawalpur": "Nawalparasi East", "parasi": "Nawalparasi West", "rukum": "Rukum West",
    "eastern rukum": "Rukum East", "western rukum": "Rukum West", "rukum purba": "Rukum East",
    "rukum paschim": "Rukum West", "udaypur": "Udayapur", "solukhumbhu": "Solukhumbu",
    "shankhuwasabha": "Sankhuwasabha", "llitpur": "Lalitpur",
}
# Plants whose DoED record has neither a district nor usable coordinates
# (placeholder 39.78,-89.65 and junk addresses). doed_id -> district.
MANUAL_DISTRICT = {1: "Rasuwa", 14: "Lamjung", 16: "Dhading", 140: "Sindhupalchok"}

# Hand-checked plant sites (doed_id -> (lat, lon, district)) for plants with
# neither usable DoED coordinates nor a naxa match, which would otherwise sit
# on a district centre. Survive re-syncs. (Midim Khola / UNHPL was here until
# the naxa table gave its river point, 7 km from the village point used.)
MANUAL_COORDS: dict = {}

# Second source of coordinates: the Nepal Hydropower Portal datasets table
# (Niti Foundation, built by NAXA; hydro.naxa.com.np), a ~2018-19 snapshot of
# DoED licence data with lat/lon for 572 projects. Where both exist it agrees
# with live DoED coordinates (35 of 36 within 2 km), so it is used whenever
# DoED's own fields are blank or a placeholder. Matched on normalised name
# plus capacity (within 20%, or 0.5 MW for small plants).
NAXA_FILE = "naxa_hydro_projects.json"
_NAXA_NOISE = re.compile(r"\b(hydro ?power|hydro-?electric|hydroelectric|project|hpp|hep|shp|hp|"
                         r"small|mini|plant|station|khola|nadi|river|the)\b")
_naxa_cache: dict = {}


def _naxa_key(name: str) -> str:
    s = re.sub(r"\(.*?\)", " ", (name or "").lower())
    return re.sub(r"[^a-z0-9]", "", _NAXA_NOISE.sub(" ", s))


def _naxa_index() -> dict:
    if "idx" not in _naxa_cache:
        import json
        import os
        path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", NAXA_FILE)
        idx: dict = {}
        try:
            with open(path, encoding="utf-8") as fh:
                rows = json.load(fh).get("projects", [])
        except (OSError, ValueError):
            rows = []
        for r in rows:
            key = _naxa_key(r.get("name", ""))
            if key:
                idx.setdefault(key, []).append(r)
        _naxa_cache["idx"] = idx
    return _naxa_cache["idx"]


def naxa_point(name: str, capacity_kw=None):
    """(lat, lon) from the naxa table for a plant, or None when no safe match."""
    rows = _naxa_index().get(_naxa_key(name))
    if not rows:
        return None
    cap = (capacity_kw or 0) / 1000.0
    best = min(rows, key=lambda r: abs((r.get("capacity_mw") or 0) - cap))
    if best.get("capacity_mw") is None or abs(best["capacity_mw"] - cap) > max(0.5, 0.2 * cap):
        return None
    return best["lat"], best["lon"]



def _centroids() -> dict:
    import json
    import os
    path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "data", "nepal_district_centroids.json")
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def match_district(name: str, cents=None):
    """DoED district label -> canonical district name in the boundary file."""
    if not name:
        return ""
    cents = cents or _centroids()
    key = re.sub(r"\s+", " ", name.strip().lower())
    if key in _DISTRICT_ALIASES:
        return _DISTRICT_ALIASES[key]
    by_low = {k.lower(): k for k in cents}
    if key in by_low:
        return by_low[key]
    best = difflib.get_close_matches(key, list(by_low), n=1, cutoff=0.8)
    return by_low[best[0]] if best else ""


_POLYS = None


def _district_polys():
    """District polygons from the simplified boundary file shipped for the map."""
    global _POLYS
    if _POLYS is None:
        import json
        import os
        path = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static", "core_analysis", "geo",
                            "nepal_districts.geojson")
        with open(path, encoding="utf-8") as fh:
            g = json.load(fh)
        _POLYS = [(f["properties"]["name"], [poly[0] for poly in f["geometry"]["coordinates"]])
                  for f in g["features"]]
    return _POLYS


def _in_ring(x, y, ring):
    inside = False
    for (x0, y0), (x1, y1) in zip(ring, ring[1:] + ring[:1]):
        if (y0 > y) != (y1 > y) and x < (x1 - x0) * (y - y0) / ((y1 - y0) or 1e-12) + x0:
            inside = not inside
    return inside


def district_at(lat: float, lon: float) -> str:
    """District containing a point, or "" outside Nepal."""
    for name, rings in _district_polys():
        if any(_in_ring(lon, lat, r) for r in rings):
            return name
    return ""


def district_from_text(text: str, cents=None) -> str:
    """A district named inside a free-text address ('Chisapani, Ilam Province 1')."""
    cents = cents or _centroids()
    low = " " + re.sub(r"[^a-z]+", " ", (text or "").lower()) + " "
    for name in sorted(cents, key=len, reverse=True):
        if " " + name.lower() + " " in low:
            return name
    for alias, name in _DISTRICT_ALIASES.items():
        if " " + alias + " " in low:
            return name
    return ""


def _parse_points(text: str, kind: str) -> list[float]:
    """All lat (or lon) values in a free-text DoED coordinate field.

    Handles ``28o 22' 22"`` / ``28°22'22"N`` DMS (often two points — intake and
    powerhouse — separated by a tab or "to") and plain decimals.
    """
    t = _html.unescape(text or "")
    lo, hi = (26, 30) if kind == "lat" else (80, 88)
    vals = []
    for m in re.finditer(r"(\d{2,3}(?:\.\d+)?)\s*(?:[o°º˚:]|deg|\s)?\s*(\d{1,2}(?:\.\d+)?)?\s*['’′:]?\s*(\d{1,2}(?:\.\d+)?)?\s*[\"”″]?", t):
        d = float(m.group(1))
        if not (lo <= int(d) <= hi):
            continue
        mi = float(m.group(2)) if m.group(2) else 0.0
        se = float(m.group(3)) if m.group(3) else 0.0
        if mi >= 60 or se >= 60:
            continue
        vals.append(d + mi / 60 + se / 3600 if d == int(d) else d)
    return vals


def parse_coords(lat_text: str, lon_text: str):
    """Midpoint of the points DoED lists, or None when unusable/outside Nepal."""
    la, lo = _parse_points(lat_text, "lat"), _parse_points(lon_text, "lon")
    if not la or not lo:
        return None
    lat, lon = sum(la) / len(la), sum(lo) / len(lo)
    if not (NEPAL_BBOX[0] <= lat <= NEPAL_BBOX[1] and NEPAL_BBOX[2] <= lon <= NEPAL_BBOX[3]):
        return None
    return round(lat, 5), round(lon, 5)


def parse_plant_detail(html: str) -> dict:
    def inp(name):
        m = re.search(r'<input[^>]*name="%s"[^>]*>' % name, html)
        v = re.search(r'value="([^"]*)"', m.group(0)) if m else None
        return _html.unescape(v.group(1)).strip() if v else ""

    def sel(name):
        m = re.search(r'<select[^>]*name="%s".*?</select>' % name, html, re.S)
        s = re.search(r"<option[^>]*selected[^>]*>([^<]*)", m.group(0)) if m else None
        return _text(s.group(1)) if s else ""

    return {"district_raw": sel("DistrictId"), "province": sel("ProvinceId"), "municipality": inp("VDCMNC"),
            "river": inp("Rivers"), "lat_raw": inp("Latitude"), "lon_raw": inp("Longitude")}


def locate(doed_id: int, detail: dict, cents=None, address: str = "",
           name: str = "", capacity_kw=None) -> dict:
    """Decide the map position for a plant from its parsed detail page.

    Priority: DoED coordinates -> naxa table -> MANUAL_COORDS -> district centre.
    DoED coordinates are used when they parse and fall inside a Nepal district
    polygon (placeholders such as Chilime's 39.78, -89.65 — a point in Illinois —
    are rejected), and that polygon then sets the district. Next comes the naxa
    table (matched on `name` + `capacity_kw`, same polygon check), then a
    hand-checked point. Otherwise the plant sits on its district centre (from the record, its address, or
    MANUAL_DISTRICT), nudged along a small golden-angle spiral by its id so
    plants in the same district do not stack on one pixel.
    """
    import math
    cents = cents or _centroids()
    district = (match_district(detail.get("district_raw", ""), cents)
                or district_from_text(" ".join([address, detail.get("municipality", "")]), cents)
                or MANUAL_DISTRICT.get(doed_id, ""))
    pt = parse_coords(detail.get("lat_raw", ""), detail.get("lon_raw", ""))
    # Precise coordinates beat the district dropdown, which sometimes holds the
    # company's office district (Rahughat Mangale: coords in Myagdi, district
    # "Lalitpur"). A point must fall inside a Nepal district polygon to count.
    at = district_at(*pt) if pt else ""
    if at:
        district = at
    c = cents.get(district)
    out = {"district": district or detail.get("district_raw", "")[:60],
           "province": (c or {}).get("province") or detail.get("province", "")[:40],
           "municipality": detail.get("municipality", "")[:120],
           "coords_raw": (detail.get("lat_raw", "") + " | " + detail.get("lon_raw", ""))[:255].strip(" |"),
           "lat": None, "lon": None, "loc_source": ""}
    nx = naxa_point(name, capacity_kw) if not at and name else None
    nx_at = district_at(*nx) if nx else ""
    if at:
        out.update(lat=pt[0], lon=pt[1], loc_source="doed")
    elif nx_at:
        nc = cents.get(nx_at) or {}
        out.update(lat=nx[0], lon=nx[1], loc_source="naxa", district=nx_at,
                   province=nc.get("province") or out["province"])
    elif doed_id in MANUAL_COORDS:
        lat, lon, dist = MANUAL_COORDS[doed_id]
        mc = cents.get(dist) or {}
        out.update(lat=lat, lon=lon, loc_source="manual", district=dist,
                   province=mc.get("province") or out["province"])
    elif c:
        ang = doed_id * 2.39996
        r = 0.03 + 0.012 * math.sqrt(doed_id % 23)
        out.update(lat=round(c["lat"] + r * math.sin(ang), 5), lon=round(c["lon"] + r * math.cos(ang), 5),
                   loc_source="district")
    return out


def sync_locations(plant_ids=None, only_missing: bool = True, pause: float = 0.3, log=print) -> dict:
    """Fetch each plant's DoED detail page and store district + map position."""
    from core_analysis.models import HydroPlant
    qs = HydroPlant.objects.all()
    if plant_ids:
        qs = qs.filter(doed_id__in=plant_ids)
    if only_missing:
        qs = qs.filter(loc_source="")
    sess, cents = requests.Session(), _centroids()
    n = {"doed": 0, "naxa": 0, "manual": 0, "district": 0, "none": 0, "failed": 0}
    for i, p in enumerate(qs, 1):
        try:
            det = parse_plant_detail(_get(f"{BASE}/PlantCreate/{p.doed_id}", sess))
        except Exception as e:
            n["failed"] += 1
            log(f"  ! {p.name}: {e}")
            continue
        loc = locate(p.doed_id, det, cents, address=p.address, name=p.name, capacity_kw=p.capacity_kw)
        for k, v in loc.items():
            setattr(p, k, v)
        if det.get("river") and not p.river:
            p.river = det["river"][:120]
        p.save()
        n[loc["loc_source"] or "none"] += 1
        if i % 25 == 0:
            log(f"  locations: {i} plants")
        time.sleep(pause)
    cache.delete(CACHE_KEY)
    return n


# ── fetch + store ───────────────────────────────────────────────────────────

def _get(url: str, session=None, retries: int = 2) -> str:
    s = session or requests
    err = None
    for attempt in range(retries + 1):
        try:
            r = s.get(url, headers={"User-Agent": _UA}, timeout=_TIMEOUT)
            r.raise_for_status()
            return r.text
        except requests.RequestException as e:  # pragma: no cover - network
            err = e
            time.sleep(2 * (attempt + 1))
    raise err


def sync(years: int = 2, fiscal_labels=None, plant_ids=None, pause: float = 0.3, log=print) -> dict:
    """Fetch the plant register and monthly energy for the latest ``years`` FYs.

    About one request per plant per fiscal year (~200 per year), paced by
    ``pause`` seconds to stay polite to the government server.
    """
    from core_analysis.models import HydroEnergyMonth, HydroPlant

    sess = requests.Session()
    plants = parse_plant_list(_get(f"{BASE}/PlantIndex/0?page=1&pageSize=1000", sess))
    if not plants:
        raise RuntimeError("DoED plant list came back empty — page layout may have changed")
    sym = match_symbols({p["company_name"] for p in plants}, _hydro_profiles())
    with transaction.atomic():
        for p in plants:
            HydroPlant.objects.update_or_create(
                doed_id=p["doed_id"], defaults={**{k: v for k, v in p.items() if k != "doed_id"},
                                                "symbol": sym.get(p["company_name"], "")})
    log(f"plants: {len(plants)} ({sum(1 for p in plants if sym.get(p['company_name']))} with a NEPSE listing)")

    fys = parse_fiscal_years(_get(f"{BASE}/EnergyDetailIndex?FiscalId=0", sess))
    if fiscal_labels:
        fys = [f for f in fys if f[1] in set(fiscal_labels)]
    else:
        fys = fys[-years:]
    targets = [p for p in plants if not plant_ids or p["doed_id"] in set(plant_ids)]
    n_rows = n_fail = 0
    for fid, label in fys:
        for i, p in enumerate(targets, 1):
            try:
                rows = parse_energy(_get(f"{BASE}/EnergyDetailIndex?PlantId={p['doed_id']}&FiscalId={fid}", sess))
            except Exception as e:  # keep going; one bad page must not stop the run
                n_fail += 1
                log(f"  ! {label} {p['name']}: {e}")
                continue
            with transaction.atomic():
                for r in rows:
                    if r["bs_month"] == ADJUSTMENT_MONTH:
                        r["bs_year"] = fy_end_year(label)
                    HydroEnergyMonth.objects.update_or_create(
                        plant_id=p["doed_id"], bs_year=r["bs_year"], bs_month=r["bs_month"],
                        defaults={**{k: v for k, v in r.items() if k not in ("bs_year", "bs_month")},
                                  "fiscal_year": label})
            n_rows += len(rows)
            if i % 25 == 0:
                log(f"  {label}: {i}/{len(targets)} plants, {n_rows} months so far")
            time.sleep(pause)
    n_roy = sync_royalty(fys, sess, log)
    cache.delete(CACHE_KEY)
    return {"plants": len(plants), "fiscal_years": [l for _, l in fys], "months": n_rows, "failed": n_fail,
            "royalty_rows": n_roy}


def sync_royalty(fys, sess=None, log=print) -> int:
    """Store each plant's royalty account (receivable / received / due) per fiscal year."""
    from core_analysis.models import HydroPlant, HydroRoyaltyYear
    known = set(HydroPlant.objects.values_list("doed_id", flat=True))
    n = 0
    for fid, label in fys:
        try:
            rows = parse_royalty_plantwise(_get(f"{BASE}/RoyaltyReceivedPlantWise/{fid}?page=1&pageSize=1000", sess))
        except Exception as e:
            log(f"  ! royalty {label}: {e}")
            continue
        with transaction.atomic():
            for r in rows:
                if r["doed_id"] not in known:
                    continue
                HydroRoyaltyYear.objects.update_or_create(
                    plant_id=r["doed_id"], fiscal_year=label,
                    defaults={k: v for k, v in r.items() if k != "doed_id"})
                n += 1
        log(f"  royalty {label}: {len(rows)} plants")
    return n


def rematch_symbols() -> int:
    """Re-run name matching on stored plants (after editing OVERRIDES)."""
    from core_analysis.models import HydroPlant
    plants = list(HydroPlant.objects.all())
    sym = match_symbols({p.company_name for p in plants}, _hydro_profiles())
    n = 0
    for p in plants:
        s = sym.get(p.company_name, "")
        if s != p.symbol:
            p.symbol = s
            p.save(update_fields=["symbol"])
            n += 1
    cache.delete(CACHE_KEY)
    return n


# ── analytics (pure) ────────────────────────────────────────────────────────

def _ym_key(y, m):
    return y * 12 + (m - 1)


def month_finished(y: int, m: int, today=None) -> bool:
    """True once BS month (y, m) has ended. DoED sometimes carries a 0-kWh
    placeholder row for the month still in progress; it must not count as the
    latest month or drag the trailing window."""
    if m > 12:            # year-end adjustment row: not a month at all
        return False
    ny, nm = (y + 1, 1) if m == 12 else (y, m + 1)
    return bs_to_ad(ny, nm) <= (today or date.today())


def sales(r) -> float | None:
    """Energy sales for a plant-month.

    Prefer DoED's "royalty chargeable" — the sales base the royalty is levied
    on — over "amount paid by NEA": the paid column is broken for some plants
    (Solu shows ~Rs 0.05/kWh while its chargeable base gives ~Rs 6/kWh and a
    clean 2% royalty). Falls back to the paid amount when chargeable is blank.
    """
    rc = r.get("royalty_chargeable")
    return rc if rc else r.get("revenue")


def plant_metrics(capacity_kw, months, cod_bs="", validity_bs="", today=None) -> dict:
    """Trailing-12-month generation/revenue, load factor, YoY and royalty facts.

    ``months`` is a list of dicts with bs_year, bs_month, total_kwh, revenue,
    royalty, royalty_chargeable. Months need not be contiguous; the trailing
    window is the 12 calendar months ending at the plant's latest month.
    """
    today = today or date.today()
    by = {_ym_key(m["bs_year"], m["bs_month"]): {**m, "revenue": sales(m)} for m in months
          if m.get("total_kwh") is not None and month_finished(m["bs_year"], m["bs_month"], today)}
    res = {"latest": None, "n12": 0, "gen12_gwh": None, "rev12_m": None, "plf": None, "yoy": None,
           "tariff": None, "dry_share": None, "royalty_rate": None, "years_op": None,
           "step_up_in": None, "license_left": None}
    cod, val = parse_bs_date(cod_bs), parse_bs_date(validity_bs)
    if cod:
        res["years_op"] = round((today - bs_to_ad(*cod)).days / 365.25, 1)
        res["step_up_in"] = round(ROYALTY_STEP_YEARS - res["years_op"], 1)
    if val:
        res["license_left"] = round((bs_to_ad(*val) - today).days / 365.25, 1)
    if not by:
        return res
    last = max(by)
    win = [by[k] for k in range(last - 11, last + 1) if k in by]
    prev = {k: by.get(k - 12) for k in range(last - 11, last + 1) if k in by}
    y, m = divmod(last, 12)
    res["latest"] = "%04d/%02d" % (y, m + 1)
    res["n12"] = len(win)
    gen = sum(r["total_kwh"] or 0 for r in win)
    rev = sum(r.get("revenue") or 0 for r in win)
    res["gen12_gwh"] = round(gen / 1e6, 3)
    res["rev12_m"] = round(rev / 1e6, 2)
    if gen:
        res["tariff"] = round(rev / gen, 2) if rev else None
        dry = sum(r["total_kwh"] or 0 for r in win if r["bs_month"] in DRY_MONTHS)
        res["dry_share"] = round(dry / gen * 100, 1) if len(win) == 12 else None
    if capacity_kw and len(win) == 12:
        res["plf"] = round(gen / (capacity_kw * 8760) * 100, 1)
    pairs = [(by[k]["total_kwh"] or 0, p["total_kwh"] or 0) for k, p in prev.items() if p and p.get("total_kwh") is not None]
    if len(pairs) >= 10:
        cur, old = sum(a for a, _ in pairs), sum(b for _, b in pairs)
        res["yoy"] = round((cur / old - 1) * 100, 1) if old else None
    rc = sum(r.get("royalty_chargeable") or 0 for r in win)
    ry = sum(r.get("royalty") or 0 for r in win)
    if rc:
        res["royalty_rate"] = round(ry / rc * 100, 1)
    res["_gen"], res["_rev"], res["_pairs"] = gen, rev, pairs
    return res


def _flag(m):
    if m["step_up_in"] is not None and 0 < m["step_up_in"] <= 3:
        return f"Royalty 2%→10% in {m['step_up_in']:.1f} yrs"
    if m["license_left"] is not None and m["license_left"] < 0:
        # Old plants (Andhikhola, NEA's Marsyangdi…) keep generating past the
        # validity DoED shows — the register was not updated after renewal.
        return "DoED license date passed — check renewal"
    if m["license_left"] is not None and m["license_left"] <= 5:
        return f"License ends in {m['license_left']:.1f} yrs"
    return ""


def _market_context(symbols):
    """Latest close and 1-month change per symbol, plus Hydro sector grades."""
    from django.db.models import Max
    from core_analysis.models import NepseDailyStockPrice
    out = {s: {} for s in symbols}
    last = NepseDailyStockPrice.objects.aggregate(d=Max("business_date"))["d"]
    if last:
        for s, c in NepseDailyStockPrice.objects.filter(business_date=last, symbol__in=symbols).values_list("symbol", "close_price"):
            out[s]["price"] = float(c)
        ago = (NepseDailyStockPrice.objects.filter(business_date__lte=last - timedelta(days=30))
               .aggregate(d=Max("business_date"))["d"])
        if ago:
            for s, c in NepseDailyStockPrice.objects.filter(business_date=ago, symbol__in=symbols).values_list("symbol", "close_price"):
                p = out[s].get("price")
                if p and c:
                    out[s]["chg30"] = round((p / float(c) - 1) * 100, 1)
    try:
        from core_analysis.services.sector_grading import build_sector_grading
        g = build_sector_grading("Hydro Power")
        for r in (g.get("rows") or []) if g.get("ok") else []:
            if r["ticker"] in out:
                out[r["ticker"]].update(grade=r["grade"], signal=r["signal"])
    except Exception:
        pass
    return out


def build_hydro_desk(force: bool = False) -> dict:
    from core_analysis.models import CompanyProfile, HydroEnergyMonth, HydroPlant

    if not force:
        hit = cache.get(CACHE_KEY)
        if hit:
            return hit
    plants = list(HydroPlant.objects.all())
    if not plants:
        return {"ok": False, "error": "No DoED data yet. Run: python manage.py sync_doed"}
    months = defaultdict(list)
    for r in HydroEnergyMonth.objects.filter(bs_month__lte=12).values(
            "plant_id", "bs_year", "bs_month", "total_kwh", "revenue", "royalty", "royalty_chargeable"):
        months[r["plant_id"]].append(r)

    from core_analysis.models import HydroRoyaltyYear
    roy = defaultdict(dict)        # plant -> fy -> {receivable, received, due}
    for r in HydroRoyaltyYear.objects.values("plant_id", "fiscal_year", "receivable", "received", "due"):
        roy[r["plant_id"]][r["fiscal_year"]] = r
    fy_labels = sorted({fy for d in roy.values() for fy in d})
    # The newest year is still running; judge arrears on the one before it.
    completed_fy = fy_labels[-2] if len(fy_labels) >= 2 else None

    prow, by_sym = [], defaultdict(list)
    for p in plants:
        m = plant_metrics(p.capacity_kw, months.get(p.doed_id, []), p.cod_bs, p.validity_bs)
        row = {"id": p.doed_id, "name": p.name, "company": p.company_name, "symbol": p.symbol,
               "river": p.river, "mw": round((p.capacity_kw or 0) / 1000, 2), "cod": p.cod_bs,
               "validity": p.validity_bs, "flag": _flag(m),
               "district": p.district, "province": p.province, "lat": p.lat, "lon": p.lon, "loc": p.loc_source,
               "kind": "listed" if p.symbol else ("nea" if "electricity authority" in p.company_name.lower() else "other"),
               **{k: v for k, v in m.items() if not k.startswith("_")}}
        ra = royalty_arrears(roy.get(p.doed_id, {}), completed_fy) if completed_fy else None
        row["royalty_paid"] = ra["paid_pct"] if ra else None
        row["royalty_due_m"] = ra["due_m"] if ra else None
        if ra and ra["arrears"]:
            row["flag"] = "; ".join(x for x in (f"Royalty arrears Rs {ra['due_m']:.1f}M (FY {completed_fy})", row["flag"]) if x)
        prow.append(row)
        if p.symbol:
            by_sym[p.symbol].append((row, m))

    names = dict(CompanyProfile.objects.filter(symbol__in=list(by_sym)).values_list("symbol", "security_name"))
    mkt = _market_context(list(by_sym))
    comps = []
    for s, items in by_sym.items():
        cap = sum(r["mw"] for r, _ in items)
        full = [(r, m) for r, m in items if m["n12"] == 12]
        gen = sum(m.get("_gen", 0) for _, m in items)
        rev = sum(m.get("_rev", 0) for _, m in items)
        pairs = [pr for _, m in items for pr in m.get("_pairs", [])]
        cur, old = sum(a for a, _ in pairs), sum(b for _, b in pairs)
        full_cap = sum(r["mw"] for r, _ in full)
        full_gen = sum(m["_gen"] for _, m in full)
        rc = [(m.get("royalty_rate"), m.get("_rev", 0)) for _, m in items if m.get("royalty_rate") is not None]
        steps = [m["step_up_in"] for _, m in items if m["step_up_in"] is not None and m["step_up_in"] > 0]
        lic = [m["license_left"] for _, m in items if m["license_left"] is not None]
        latest = [m["latest"] for _, m in items if m["latest"]]
        cy = {}
        for r, _ in items:
            for fy, v in roy.get(r["id"], {}).items():
                acc = cy.setdefault(fy, {"receivable": 0.0, "received": 0.0, "due": 0.0})
                for k in acc:
                    acc[k] += v.get(k) or 0.0
        ra = royalty_arrears(cy, completed_fy) if completed_fy else None
        flags = [r["flag"] for r, _ in items if r["flag"]]
        comps.append({
            "symbol": s, "name": names.get(s, items[0][0]["company"]),
            "plants": len(items), "plant_names": ", ".join(r["name"] for r, _ in items),
            "mw": round(cap, 2),
            "gen12_gwh": round(gen / 1e6, 2) if gen else None,
            "rev12_m": round(rev / 1e6, 1) if rev else None,
            "plf": round(full_gen / (full_cap * 1000 * 8760) * 100, 1) if full_cap else None,
            "yoy": round((cur / old - 1) * 100, 1) if old and len(pairs) >= 10 else None,
            "tariff": round(rev / gen, 2) if gen and rev else None,
            "royalty_rate": round(sum(a * w for a, w in rc) / sum(w for _, w in rc), 1) if rc and sum(w for _, w in rc) else None,
            "step_up_in": min(steps) if steps else None,
            "license_left": min(lic) if lic else None,
            "latest": max(latest) if latest else None,
            "stale": bool(latest) and min(latest) != max(latest),
            # Company arrears are judged on the combined account of all its
            # plants; per-plant arrears notes are dropped here to avoid repeats.
            "flag": "; ".join(dict.fromkeys(
                ([f"Royalty arrears Rs {ra['due_m']:.1f}M (FY {completed_fy})"] if ra and ra["arrears"] else [])
                + [x for f in flags for x in f.split("; ") if not x.startswith("Royalty arrears")])),
            "no_data": not latest,
            "royalty_paid": ra["paid_pct"] if ra else None,
            "royalty_due_m": ra["due_m"] if ra else None,
            "royalty_arrears": bool(ra and ra["arrears"]),
            **mkt.get(s, {}),
        })
    comps.sort(key=lambda c: -(c["gen12_gwh"] or 0))

    listed_mw = sum(c["mw"] for c in comps)
    all_mw = sum(r["mw"] for r in prow)
    # "Data to" = the month most plants have reached. A few plants post ahead
    # of the rest (Khimti is often 2–3 months ahead), so the max overstates it.
    lat = [r["latest"] for r in prow if r["latest"]]
    latest = max(set(lat), key=lambda v: (lat.count(v), v)) if lat else None
    # Listed-sector YoY: same-month generation pairs across every listed plant.
    pairs = [pr for items in by_sym.values() for _, m in items for pr in m.get("_pairs", [])]
    cur, old = sum(a for a, _ in pairs), sum(b for _, b in pairs)
    unmatched = sorted({p.company_name for p in plants if not p.symbol and p.company_name})
    payload = {
        "ok": True,
        "latest": latest,
        "latest_label": _bs_label(latest),
        "kpis": {
            "plants": len(plants), "mw": round(all_mw, 1), "listed": len(comps),
            "listed_mw": round(listed_mw, 1), "listed_share": round(listed_mw / all_mw * 100, 1) if all_mw else None,
            "yoy": round((cur / old - 1) * 100, 1) if old else None,
            "arrears": sum(1 for c in comps if c.get("royalty_arrears")),
            "royalty_fy": completed_fy,
            "step_soon": sum(1 for r in prow if r["symbol"] and r["step_up_in"] is not None and 0 < r["step_up_in"] <= 3),
        },
        "companies": comps,
        "plants": sorted(prow, key=lambda r: -(r["gen12_gwh"] or 0)),
        "unmatched": unmatched,
    }
    cache.set(CACHE_KEY, payload, CACHE_TTL)
    return payload


def _bs_label(ym):
    if not ym:
        return ""
    y, m = ym.split("/")
    return f"{BS_MONTHS[int(m)]} {y} (~{bs_to_ad(int(y), int(m)):%b %Y})"


DROP_FLAG_PCT = -40.0     # month down this much vs the same month last year -> possible disruption


def monthly_series(symbol: str = "", plant_id=None) -> dict:
    """Monthly generation + revenue for one company (all its plants) or one plant."""
    from core_analysis.models import HydroEnergyMonth, HydroPlant
    qs = HydroEnergyMonth.objects.filter(bs_month__lte=12)     # months only, no year-end adjustment
    if plant_id:
        qs = qs.filter(plant_id=plant_id)
        plants = list(HydroPlant.objects.filter(doed_id=plant_id))
    else:
        qs = qs.filter(plant__symbol=symbol)
        plants = list(HydroPlant.objects.filter(symbol=symbol))
    agg = defaultdict(lambda: [0.0, 0.0, set()])
    for r in qs.values("plant_id", "bs_year", "bs_month", "total_kwh", "revenue", "royalty_chargeable"):
        if not month_finished(r["bs_year"], r["bs_month"]):
            continue
        a = agg[(r["bs_year"], r["bs_month"])]
        a[0] += r["total_kwh"] or 0
        a[1] += sales(r) or 0
        a[2].add(r["plant_id"])
    keys = sorted(agg)
    # Plants post to DoED on different schedules, so the newest months of a
    # multi-plant company are often incomplete (API: 1 of 3 plants posted
    # Shrawan 2083, reading as -85%). Trailing months reported by fewer plants
    # than reported over the past year are flagged partial: no YoY, faded bar.
    recent = set().union(*(agg[k][2] for k in keys[-12:])) if keys else set()
    partial = set()
    for k in reversed(keys):
        if len(agg[k][2]) < len(recent):
            partial.add(k)
        else:
            break
    cap_kw = sum(p.capacity_kw or 0 for p in plants)
    # Commercial operation dates: a month with no "last year" before the first COD is a new
    # plant, not missing data; a later COD inside the window means capacity was added.
    cods = []
    for p in plants:
        try:
            cy, cm = (int(x) for x in (p.cod_bs or "").split("/")[:2])
            cods.append({"plant": p.name, "cod_bs": p.cod_bs, "ym": (cy, cm), "label": f"{BS_MONTHS[cm]} {cy}"})
        except (ValueError, KeyError):
            pass
    first_cod = min((c["ym"] for c in cods), default=None)
    rows = []
    for y, m in keys:
        g, rv, ids = agg[(y, m)]
        prev = agg.get((y - 1, m))
        prev2 = agg.get((y - 2, m))
        part = (y, m) in partial
        yoy = (g / prev[0] - 1) * 100 if prev and prev[0] and not part else None
        note = ""
        if not prev and first_cod and (y - 1, m) < first_cod:
            note = "no last year - plant was not running a year earlier (COD " + next(c["label"] for c in cods if c["ym"] == first_cod) + ")"
        elif prev and not prev[0] and g > 0 and not part:
            note = "no generation in the same month last year (plant stopped) - YoY not comparable"
        elif yoy is not None and yoy <= DROP_FLAG_PCT and prev[0] >= 0.05e6:
            note = "big drop vs last year - check for flood, landslide, shutdown or grid curtailment"
        elif g == 0 and not part and prev and prev[0]:
            note = "big drop vs last year - check for flood, landslide, shutdown or grid curtailment"
        rows.append({
            "ym": "%04d/%02d" % (y, m), "label": f"{BS_MONTHS[m][:3]} {str(y)[2:]}",
            "ad": f"{bs_to_ad(y, m):%b %Y}", "gwh": round(g / 1e6, 3), "rev_m": round(rv / 1e6, 2),
            "prev_gwh": round(prev[0] / 1e6, 3) if prev and not part else None,
            "prev2_gwh": round(prev2[0] / 1e6, 3) if prev2 and not part else None,
            "prev_rev_m": round(prev[1] / 1e6, 2) if prev and not part else None,
            "note": note, "drop": bool(note.startswith("big drop")),
            "cf": round(g / (cap_kw * 24 * 30.44) * 100, 1) if cap_kw and not part else None,
            "dry": m in DRY_MONTHS,
            "partial": f"{len(ids)} of {len(recent)} plants reported" if part else "",
        })
    return {"ok": True, "symbol": symbol, "plant_id": plant_id, "mw": round(cap_kw / 1000, 2),
            "plants": [p.name for p in plants], "rows": rows,
            "cods": [{"plant": c["plant"], "cod_bs": c["cod_bs"], "label": c["label"]} for c in cods]}


# ── disruption record ───────────────────────────────────────────────────────
DISRUPTION_MIN_PREV_GWH = 0.05   # ignore drops from a near-zero base (test runs, tiny plants)


def detect_disruptions(log=print) -> dict:
    """Store every plant-month that fell DROP_FLAG_PCT+ (or to zero) against a year earlier.

    Per plant, not per company, so one stopped plant of a group is not hidden by the others.
    Re-running updates the figures but keeps any ``cause`` typed on the desk; rows whose month
    no longer qualifies (DoED revised the data) are removed unless they carry a cause.
    """
    from core_analysis.models import HydroDisruption, HydroEnergyMonth, HydroPlant

    cap = dict(HydroPlant.objects.values_list("doed_id", "capacity_kw"))
    data = {}
    for r in HydroEnergyMonth.objects.filter(bs_month__lte=12).values(
            "plant_id", "bs_year", "bs_month", "total_kwh", "revenue", "royalty_chargeable"):
        if month_finished(r["bs_year"], r["bs_month"]):
            data[(r["plant_id"], r["bs_year"], r["bs_month"])] = (r["total_kwh"] or 0.0, sales(r))
    found = {}
    for (pid, y, m), (kwh, rev) in data.items():
        prev = data.get((pid, y - 1, m))
        if not prev or prev[0] / 1e6 < DISRUPTION_MIN_PREV_GWH:
            continue
        # A month above the plant's physical maximum (capacity x 32 days x 24 h, +10%) is a
        # DoED data error, not a real base - skip rather than record a fake "drop".
        max_kwh = (cap.get(pid) or 0) * 24 * 32 * 1.1
        if max_kwh and (prev[0] > max_kwh or kwh > max_kwh):
            continue
        yoy = (kwh / prev[0] - 1) * 100
        if kwh == 0 or yoy <= DROP_FLAG_PCT:
            found[(pid, y, m)] = {
                "kind": "stopped" if kwh == 0 else "drop",
                "gwh": round(kwh / 1e6, 3), "prev_gwh": round(prev[0] / 1e6, 3), "yoy_pct": round(yoy, 1),
                "revenue_m": round(rev / 1e6, 2) if rev is not None else None,
                "prev_revenue_m": round(prev[1] / 1e6, 2) if prev[1] is not None else None,
                "revenue_loss_m": round((prev[1] - (rev or 0)) / 1e6, 2) if prev[1] is not None else None,
            }
    existing = {(d.plant_id, d.bs_year, d.bs_month): d for d in HydroDisruption.objects.all()}
    new = 0
    for (pid, y, m), vals in found.items():
        d = existing.get((pid, y, m))
        if d:
            for k, v in vals.items():
                setattr(d, k, v)
            d.save()
        else:
            HydroDisruption.objects.create(plant_id=pid, bs_year=y, bs_month=m, **vals)
            new += 1
    gone = [d.pk for key, d in existing.items() if key not in found and not d.cause]
    HydroDisruption.objects.filter(pk__in=gone).delete()
    res = {"records": len(found), "new": new, "removed": len(gone)}
    log(f"hydro disruptions: {res['records']} plant-months ({res['new']} new, {res['removed']} removed)")
    return res


def disruption_rows(symbol: str = "") -> list[dict]:
    """Stored disruptions (newest first) for the desk, optionally one company."""
    from core_analysis.models import HydroDisruption

    qs = HydroDisruption.objects.select_related("plant")
    if symbol:
        qs = qs.filter(plant__symbol=symbol)
    out = []
    for d in qs:
        out.append({
            "id": d.id, "plant_id": d.plant_id, "symbol": d.plant.symbol, "plant": d.plant.name, "company": d.plant.company_name,
            "mw": round((d.plant.capacity_kw or 0) / 1000, 2), "ym": "%04d/%02d" % (d.bs_year, d.bs_month),
            "label": f"{BS_MONTHS[d.bs_month]} {d.bs_year}", "ad": f"{bs_to_ad(d.bs_year, d.bs_month):%b %Y}",
            "dry": d.bs_month in DRY_MONTHS, "kind": d.kind, "gwh": d.gwh, "prev_gwh": d.prev_gwh, "yoy_pct": d.yoy_pct,
            "revenue_m": d.revenue_m, "prev_revenue_m": d.prev_revenue_m, "revenue_loss_m": d.revenue_loss_m,
            "cause": d.cause,
        })
    return out
