"""NEA daily "Energy Details" panel (https://nea.org.np/en), stored one row per day.

The NEA homepage shows the previous day's national energy figures in a small grid under an
"Energy Details" heading: NEA, NEA subsidiary and IPP generation, import, export,
interruption, total / national energy demand and peak demand. Each cell is a <div> with
two <span>s - value ("6,991 MWh") and label ("NEA"); placeholder cells are class "invisible".

``published_on`` is the local date the figures were read (they describe the day before).
Synced daily with the hydro research sheet (scripts/hydro_research_sync.bat).
"""
from __future__ import annotations

import re
from datetime import date
from html.parser import HTMLParser

import requests

URL = "https://nea.org.np/en"
HEADERS = {"User-Agent": "Mozilla/5.0 (NEPSE analytics desk; daily NEA energy panel)"}
LABEL_TO_FIELD = {
    "NEA": "nea_mwh",
    "NEA Subsidiary Companies": "nea_subsidiary_mwh",
    "IPP": "ipp_mwh",
    "Import": "import_mwh",
    "Export": "export_mwh",
    "Interruption": "interruption_mwh",
    "Total Energy Demand": "total_demand_mwh",
    "National Energy Demand": "national_demand_mwh",
    "Total Peak Demand": "total_peak_mw",
    "National Peak Demand": "national_peak_mw",
}
_VALUE = re.compile(r"^([\d,]+(?:\.\d+)?)")
_HEADINGS = {"h1", "h2", "h3", "h4", "h5", "h6"}


class _Panel(HTMLParser):
    """Span texts of each child <div> of the first div.grid-3x3 after an 'Energy Details' heading."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.depth = 0
        self.htag, self.htext = None, []
        self.heading = False
        self.grid = None
        self.done = False
        self.cell, self.spans, self.span = None, [], None
        self.cells = []

    def handle_starttag(self, tag, attrs):
        if self.done:
            return
        cls = (dict(attrs).get("class") or "").split()
        if not self.heading and tag in _HEADINGS:
            self.htag, self.htext = tag, []
            return
        if tag == "div":
            self.depth += 1
            if self.heading and self.grid is None and "grid-3x3" in cls:
                self.grid = self.depth
            elif self.grid is not None and self.depth == self.grid + 1:
                self.cell, self.spans = cls, []
        elif tag == "span" and self.cell is not None:
            self.span = []

    def handle_endtag(self, tag):
        if self.done:
            return
        if tag == self.htag:
            if re.search(r"energy\s+details", " ".join("".join(self.htext).split()), re.I):
                self.heading = True
            self.htag = None
            return
        if tag == "span" and self.span is not None:
            self.spans.append(" ".join("".join(self.span).split()))
            self.span = None
        elif tag == "div":
            if self.cell is not None and self.depth == (self.grid or 0) + 1:
                self.cells.append((self.cell, self.spans))
                self.cell = None
            elif self.grid is not None and self.depth == self.grid:
                self.done = True
            self.depth -= 1

    def handle_data(self, data):
        if self.htag is not None:
            self.htext.append(data)
        if self.span is not None:
            self.span.append(data)


def parse(html: str) -> dict:
    """{field: value} from the NEA homepage. Raises ValueError if the panel is missing."""
    p = _Panel()
    p.feed(html)
    p.close()
    if not p.heading or p.grid is None:
        raise ValueError("NEA 'Energy Details' panel not found - page layout changed?")
    out = {}
    for cls, spans in p.cells:
        if "invisible" in cls or len(spans) < 2:
            continue
        field = LABEL_TO_FIELD.get(spans[1])
        m = _VALUE.match(spans[0].strip())
        if field and m:
            out[field] = float(m.group(1).replace(",", ""))
    if not out:
        raise ValueError("NEA 'Energy Details' panel has no readable figures")
    return out


def fetch() -> str:
    r = requests.get(URL, headers=HEADERS, timeout=45)
    r.raise_for_status()
    return r.text


def _same(a: dict, b: dict) -> bool:
    return all(a.get(f) == b.get(f) for f in LABEL_TO_FIELD.values())


def sync(html: str | None = None, today: date | None = None) -> dict:
    """Read the panel and upsert today's row. Returns the stored figures.

    NEA does not refresh the panel every day (weekends, holidays). When the figures are the
    same as the last stored earlier day, nothing is stored: a copy under a new date would
    show as a real day with a 0% change on every figure.
    """
    from core_analysis.models import NeaEnergyDay

    figures = parse(html if html is not None else fetch())
    day = today or date.today()
    fields = list(LABEL_TO_FIELD.values())
    prev = NeaEnergyDay.objects.filter(published_on__lt=day).order_by("-published_on").values("published_on", *fields).first()
    if prev and _same({f: figures.get(f) for f in fields}, prev):
        return {"published_on": prev["published_on"].isoformat(), "unchanged": True, **figures}
    NeaEnergyDay.objects.update_or_create(published_on=day, defaults=figures)
    return {"published_on": day.isoformat(), **figures}


def latest(n: int = 2) -> list[dict]:
    """The last ``n`` distinct days, newest first, as plain dicts.

    A row that repeats the day before it is a re-read of an unrefreshed panel; the earlier
    date is kept and the repeat is skipped.
    """
    from core_analysis.models import NeaEnergyDay

    fields = ["published_on"] + list(LABEL_TO_FIELD.values())
    rows = list(NeaEnergyDay.objects.order_by("-published_on").values(*fields)[:n * 3 + 3])
    out = []
    for i, r in enumerate(rows):
        if i + 1 < len(rows) and _same(r, rows[i + 1]):
            continue
        out.append(r)
    out = out[:n]
    for r in out:
        r["published_on"] = r["published_on"].isoformat()
    return out
