#!/usr/bin/env python3
"""Standalone scraper for the daily "Energy Details" panel on the NEA homepage.

Nepal Electricity Authority (https://nea.org.np/en) publishes yesterday's energy
figures (NEA / subsidiary / IPP generation, import, export, demand, peak) in a
small grid on its homepage. This script fetches that page, extracts the grid and
writes it to a JSON file.

* Pure standard library - no `pip install` needed (Python 3.8+).
* Same output schema as scripts/scrape_nea.py, so the file is a drop-in
  replacement for public/data/nea-energy.json.
* Retries on network errors, writes atomically (a failed run never leaves a
  half-written or empty file behind) and exits non-zero on failure.

Usage:
    python scrape_nea_energy.py                      # writes ./nea-energy.json
    python scrape_nea_energy.py -o data/nea.json     # custom output path
    python scrape_nea_energy.py --stdout             # print JSON, write nothing
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
import tempfile
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from html.parser import HTMLParser
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

NEA_URL = "https://nea.org.np/en"
USER_AGENT = "Mozilla/5.0 (compatible; NepalEnergyAtlasBot/1.0)"

# Label shown on the NEA page -> stable key in the "metrics" object.
LABEL_TO_KEY: Dict[str, str] = {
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

HEADING_TAGS = {"h1", "h2", "h3", "h4", "h5", "h6"}
VALUE_RE = re.compile(r"^([\d,]+(?:\.\d+)?)\s*([A-Za-z]+)?")


class ScrapeError(RuntimeError):
    """Raised when the page cannot be fetched or the panel cannot be parsed."""


# --------------------------------------------------------------------------- #
# Fetching
# --------------------------------------------------------------------------- #
def fetch_html(url: str, timeout: float, retries: int) -> str:
    """GET `url` and return the decoded body, retrying with backoff."""
    request = urllib.request.Request(
        url,
        headers={"User-Agent": USER_AGENT, "Accept": "text/html,application/xhtml+xml"},
    )
    last_error: Optional[Exception] = None
    for attempt in range(1, retries + 1):
        try:
            with urllib.request.urlopen(request, timeout=timeout) as resp:
                charset = resp.headers.get_content_charset() or "utf-8"
                return resp.read().decode(charset, errors="replace")
        except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
            last_error = exc
            if attempt < retries:
                wait = 2 ** attempt
                print(f"[warn] fetch attempt {attempt} failed ({exc}); retrying in {wait}s",
                      file=sys.stderr)
                time.sleep(wait)
    raise ScrapeError(f"Could not fetch {url} after {retries} attempts: {last_error}")


# --------------------------------------------------------------------------- #
# Parsing
# --------------------------------------------------------------------------- #
class EnergyDetailsParser(HTMLParser):
    """Finds the 'Energy Details' heading, then the first `div.grid-3x3` after
    it, and collects the span texts of each direct child <div> of that grid.

    Each grid cell looks like:
        <div class="d-flex ...">
            <span>6,991 MWh</span>
            <span>NEA</span>
        </div>
    Placeholder cells carry the class "invisible" and the label "Empty".
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.div_depth = 0
        # heading detection
        self._heading_tag: Optional[str] = None
        self._heading_text: List[str] = []
        self.found_heading = False
        # grid detection
        self._grid_depth: Optional[int] = None
        self.found_grid = False
        self.done = False
        # current cell
        self._cell_classes: Optional[List[str]] = None
        self._cell_spans: List[str] = []
        self._span_buf: Optional[List[str]] = None
        # output: list of (classes, [span texts])
        self.cells: List[Tuple[List[str], List[str]]] = []

    def handle_starttag(self, tag: str, attrs: List[Tuple[str, Optional[str]]]) -> None:
        if self.done:
            return
        classes = (dict(attrs).get("class") or "").split()

        if not self.found_heading and tag in HEADING_TAGS:
            self._heading_tag = tag
            self._heading_text = []
            return

        if tag == "div":
            self.div_depth += 1
            if self.found_heading and self._grid_depth is None and "grid-3x3" in classes:
                self._grid_depth = self.div_depth
                self.found_grid = True
            elif self._grid_depth is not None and self.div_depth == self._grid_depth + 1:
                self._cell_classes = classes
                self._cell_spans = []
        elif tag == "span" and self._cell_classes is not None:
            self._span_buf = []

    def handle_endtag(self, tag: str) -> None:
        if self.done:
            return

        if tag == self._heading_tag:
            text = " ".join("".join(self._heading_text).split())
            if re.search(r"energy\s+details", text, re.I):
                self.found_heading = True
            self._heading_tag = None
            return

        if tag == "span" and self._span_buf is not None:
            self._cell_spans.append(" ".join("".join(self._span_buf).split()))
            self._span_buf = None
        elif tag == "div":
            if self._cell_classes is not None and self.div_depth == (self._grid_depth or 0) + 1:
                self.cells.append((self._cell_classes, self._cell_spans))
                self._cell_classes = None
            elif self._grid_depth is not None and self.div_depth == self._grid_depth:
                self.done = True  # grid closed - stop collecting
            self.div_depth -= 1

    def handle_data(self, data: str) -> None:
        if self._heading_tag is not None:
            self._heading_text.append(data)
        if self._span_buf is not None:
            self._span_buf.append(data)


def parse_numeric_value(raw: str) -> Tuple[Optional[float], str]:
    """'7,056 MWh' -> (7056.0, 'MWh'); unparsable -> (None, '')."""
    match = VALUE_RE.match(raw.strip())
    if not match:
        return None, ""
    return float(match.group(1).replace(",", "")), match.group(2) or ""


def parse_energy_details(html: str, source_url: str = NEA_URL) -> Dict[str, Any]:
    parser = EnergyDetailsParser()
    parser.feed(html)
    parser.close()

    if not parser.found_heading:
        raise ScrapeError("Could not find the 'Energy Details' heading - page layout changed?")
    if not parser.found_grid:
        raise ScrapeError("Found 'Energy Details' but no 'grid-3x3' container after it.")

    metrics: Dict[str, float] = {}
    items: List[Dict[str, Any]] = []

    for classes, spans in parser.cells:
        if "invisible" in classes or len(spans) < 2:
            continue
        display, label = spans[0], spans[1]
        if not label or label.lower() == "empty":
            continue

        value, unit = parse_numeric_value(display)
        items.append({"label": label, "display": display, "value": value, "unit": unit})

        key = LABEL_TO_KEY.get(label)
        if key is None:
            print(f"[warn] unknown label on NEA page: {label!r} (kept in 'items' only)",
                  file=sys.stderr)
        elif value is not None:
            metrics[key] = value

    if not metrics:
        raise ScrapeError("Parsed zero metrics from the Energy Details grid.")

    missing = [k for k in LABEL_TO_KEY.values() if k not in metrics]
    if missing:
        print(f"[warn] metrics missing this run: {', '.join(missing)}", file=sys.stderr)

    return {
        "source": source_url,
        "scraped_at": datetime.now(timezone.utc).isoformat(),
        "metrics": metrics,
        "items": items,
    }


# --------------------------------------------------------------------------- #
# Output
# --------------------------------------------------------------------------- #
def write_json_atomic(data: Dict[str, Any], path: Path) -> None:
    """Write to a temp file in the same folder, then rename over the target."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(tmp_name, path)
    except BaseException:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def main(argv: Optional[List[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="Scrape NEA daily Energy Details to JSON.")
    ap.add_argument("-o", "--output", default="nea-energy.json",
                    help="output JSON path (default: ./nea-energy.json)")
    ap.add_argument("--url", default=NEA_URL, help=f"page to scrape (default: {NEA_URL})")
    ap.add_argument("--timeout", type=float, default=30, help="request timeout in seconds")
    ap.add_argument("--retries", type=int, default=3, help="fetch attempts before giving up")
    ap.add_argument("--stdout", action="store_true", help="print JSON to stdout instead of writing")
    args = ap.parse_args(argv)

    try:
        html = fetch_html(args.url, timeout=args.timeout, retries=max(1, args.retries))
        data = parse_energy_details(html, source_url=args.url)
    except ScrapeError as exc:
        print(f"[error] {exc}", file=sys.stderr)
        return 1

    if args.stdout:
        print(json.dumps(data, indent=2, ensure_ascii=False))
        return 0

    out = Path(args.output).resolve()
    write_json_atomic(data, out)
    print(f"Saved {len(data['metrics'])} metrics to {out}")
    for item in data["items"]:
        print(f"  {item['label']:<26} {item['display']}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
