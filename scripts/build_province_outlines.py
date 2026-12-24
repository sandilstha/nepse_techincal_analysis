"""Province outlines from nepal_districts.geojson: an edge shared by two
districts of the same province is interior and dropped; the rest are chained
into LineStrings per province. Also a label point per province.

The district file was simplified per district, so many shared borders do not
match vertex for vertex; an unshared edge is dropped when a point just to
each side of it falls in the same province.

Usage (project root):
    venv\\Scripts\\python scripts\\build_province_outlines.py \\
        core_analysis/static/core_analysis/geo/nepal_districts.geojson \\
        core_analysis/static/core_analysis/geo/nepal_provinces.geojson
"""
import json, sys
from collections import defaultdict, Counter
src, out = sys.argv[1], sys.argv[2]
g = json.load(open(src, encoding="utf-8"))
R = lambda p: (round(p[0], 5), round(p[1], 5))
edges = defaultdict(list)           # undirected edge -> [province,...]
area_pts = defaultdict(list)
for f in g["features"]:
    prov = f["properties"]["province"]
    for poly in f["geometry"]["coordinates"]:
        ring = [R(p) for p in poly[0]]
        area_pts[prov].extend(ring)
        for a, b in zip(ring, ring[1:]):
            if a != b:
                edges[frozenset((a, b))].append(prov)
mult = Counter(len(v) for v in edges.values())
print("edge multiplicity", dict(mult))
# District polygons for point-in-polygon tests (bbox prefilter).
polys = []
for f in g["features"]:
    for poly in f["geometry"]["coordinates"]:
        ring = poly[0]
        xs = [q[0] for q in ring]; ys = [q[1] for q in ring]
        polys.append((f["properties"]["province"], min(xs), max(xs), min(ys), max(ys), ring))
def inside(x, y, ring):
    c = False; j = len(ring) - 1
    for i in range(len(ring)):
        xi, yi = ring[i]; xj, yj = ring[j]
        if (yi > y) != (yj > y) and x < (xj - xi) * (y - yi) / (yj - yi) + xi:
            c = not c
        j = i
    return c
def prov_at(x, y):
    for pv, x0, x1, y0, y1, ring in polys:
        if x0 <= x <= x1 and y0 <= y <= y1 and inside(x, y, ring):
            return pv
    return None
EPS = float(sys.argv[3]) if len(sys.argv) > 3 else 0.006
keep = defaultdict(list)            # province -> boundary edges
for e, provs in edges.items():
    if len(provs) == 2 and provs[0] == provs[1]:
        continue                     # exact shared edge inside one province
    a, b = tuple(e)
    if len(provs) == 1:
        # Unshared edge: neighbouring districts were simplified separately, so
        # look a little to each side; same province both sides = interior.
        mx, my = (a[0] + b[0]) / 2, (a[1] + b[1]) / 2
        dx, dy = b[0] - a[0], b[1] - a[1]; n = (dx * dx + dy * dy) ** 0.5 or 1
        nx, ny = -dy / n * EPS, dx / n * EPS
        s1, s2 = prov_at(mx + nx, my + ny), prov_at(mx - nx, my - ny)
        if s1 is not None and s1 == s2:
            continue
    for p in set(provs):
        keep[p].append((a, b))
feats = []
for prov, es in sorted(keep.items()):
    adj = defaultdict(list)
    for a, b in es:
        adj[a].append(b); adj[b].append(a)
    used, lines = set(), []
    for a, b in es:
        if frozenset((a, b)) in used: continue
        used.add(frozenset((a, b))); line = [a, b]
        for end in (1, 0):            # extend both ends
            while True:
                tip = line[-1] if end else line[0]
                nxt = [n for n in adj[tip] if frozenset((tip, n)) not in used]
                if len(adj[tip]) != 2 or not nxt: break
                used.add(frozenset((tip, nxt[0])))
                line.append(nxt[0]) if end else line.insert(0, nxt[0])
        length = sum(((x1 - x0) ** 2 + (y1 - y0) ** 2) ** 0.5 for (x0, y0), (x1, y1) in zip(line, line[1:]))
        if length >= 0.05:              # drop specks left by mismatched districts
            lines.append([list(p) for p in line])
    pts = area_pts[prov]
    lon = sum(p[0] for p in pts) / len(pts); lat = sum(p[1] for p in pts) / len(pts)
    feats.append({"type": "Feature", "properties": {"province": prov, "kind": "border"},
                  "geometry": {"type": "MultiLineString", "coordinates": lines}})
    feats.append({"type": "Feature", "properties": {"province": prov, "kind": "label"},
                  "geometry": {"type": "Point", "coordinates": [round(lon, 4), round(lat, 4)]}})
    print(f"{prov:14s} {len(es):5d} edges -> {len(lines):3d} lines, label {lat:.2f},{lon:.2f}")
json.dump({"type": "FeatureCollection", "features": feats}, open(out, "w", encoding="utf-8"), separators=(",", ":"))
