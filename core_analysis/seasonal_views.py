"""Seasonal Return — month-to-month data export (CSV / Excel).

The RRG → Seasonal desk renders its "Monthly Seasonality by Index" matrix from
``build_seasonal_payload()``. This streams that same matrix as a download, with
every month labelled in BOTH the Nepali (Bikram Sambat) and the English
calendar, and both metrics the table toggles between — average Return % and
Opportunity % — in one file. No filters: the payload is global, so the export is
a single plain GET, not a parametrised report.
"""
from __future__ import annotations

import csv
import io
import logging
from datetime import date as _date

from django.http import HttpResponse, StreamingHttpResponse
from django.views.decorators.http import require_GET

from core_analysis.services.seasonal_returns import build_monthly_closes, build_seasonal_payload

logger = logging.getLogger(__name__)


def _num(text):
    """Formatted cell -> number for the sheet: '+5.60%' -> 5.6, '-2.17%' -> -2.17.

    A blank / dash / non-numeric cell (an index with no history for that month)
    becomes "" so the column stays numeric rather than carrying a stray label.
    """
    if text is None:
        return ""
    s = str(text).strip().replace("%", "").replace(",", "").replace("+", "")
    if s in ("", "-", "--", "—", "n/a", "N/A", "NA", "None"):
        return ""
    try:
        return float(s)
    except ValueError:
        return ""


def _seasonal_table():
    """(headers, rows) for the month-to-month export, or (None, None, reason)."""
    P = build_seasonal_payload()
    if not P.get("ok"):
        return None, None, (P.get("reason") or "Seasonal data is not available yet.")

    cols = P.get("columns") or []
    headers = ["Nepali Month", "English Month"]
    for c in cols:
        headers.append(f'{c["label"]} - Return %')
        headers.append(f'{c["label"]} - Opportunity %')
    headers += ["All Indices - Return %", "All Indices - Opportunity %"]

    rows = []
    for r in P.get("matrix_rows") or []:
        row = [r.get("month_np", ""), r.get("month", "")]
        for cell in r.get("cells") or []:
            row.append(_num(cell.get("ret_text")))
            row.append(_num(cell.get("opp_text")))
        ra = r.get("row_avg") or {}
        row.append(_num(ra.get("ret_text")))
        row.append(_num(ra.get("opp_text")))
        rows.append(row)

    # Trailing "Average" row across all months (total_row uses `grand` for the
    # all-index column, `cells` for the per-index averages).
    tr = P.get("total_row")
    if isinstance(tr, dict) and tr.get("cells"):
        row = ["", tr.get("label") or "Average"]
        for cell in tr["cells"]:
            row.append(_num(cell.get("ret_text")))
            row.append(_num(cell.get("opp_text")))
        g = tr.get("grand") or {}
        row.append(_num(g.get("ret_text")))
        row.append(_num(g.get("opp_text")))
        rows.append(row)

    return headers, rows, None


_CLOSE_HEADERS = [
    "Index", "Year", "Month No", "English Month", "Nepali Month", "Period",
    "Last Session", "Close", "High", "Low", "Sessions", "Monthly Return %", "Flags",
]


def _closes_table(data=None):
    """(headers, rows) of every index's month-end closes (long format), or
    (None, None, reason). Same cleaned history the seasonality matrix uses."""
    data = data or build_monthly_closes()
    if not data.get("ok"):
        return None, None, (data.get("reason") or "Monthly close data is not available yet.")
    rows = [
        [r["index"], r["year"], r["month_no"], r["month"], r["month_np"], r["period"],
         r["last_date"], _blank(r["close"]), _blank(r["high"]), _blank(r["low"]),
         r["sessions"], _blank(r["return_pct"]), r["flags"]]
        for r in data.get("rows") or []
    ]
    return list(_CLOSE_HEADERS), rows, None


def _close_matrix(data):
    """Wide sheet: one row per month (oldest first), one Close column per index."""
    indices = data.get("indices") or []
    grid = {}
    for r in data.get("rows") or []:
        key = (r["period"], r["month"], r["month_np"])
        grid.setdefault(key, {})[r["index"]] = r["close"]
    headers = ["Period", "English Month", "Nepali Month"] + indices
    rows = [
        list(key) + [_blank(grid[key].get(i)) for i in indices]
        for key in sorted(grid)
    ]
    return headers, rows


def _filter_closes(data, picked):
    """Keep only the picked indices (case-insensitive label match), preserving
    the desk's index order. No match at all -> an ok=False payload (400)."""
    want = {p.lower() for p in picked}
    indices = [i for i in data.get("indices") or [] if i.lower() in want]
    if not indices:
        return {"ok": False, "reason": "Unknown index: " + ", ".join(picked)}
    keep = set(indices)
    return {"ok": True, "indices": indices,
            "rows": [r for r in data.get("rows") or [] if r["index"] in keep]}


def _slug(text):
    return "".join(c if c.isalnum() else "_" for c in text.lower()).strip("_")[:60] or "index"


def _blank(v):
    return "" if v is None else v


@require_GET
def seasonal_export(request):
    """Download the seasonal data as CSV or Excel.

    ``dataset=matrix`` (default) is the month-to-month seasonality matrix;
    ``dataset=closes`` is the raw month-end closing data of every index behind
    it, with irregularity flags. The Excel matrix download also carries the
    closes as two extra sheets ("Monthly Closes" long, "Close Matrix" wide).
    """
    fmt = (request.GET.get("format") or "csv").strip().lower()
    if fmt not in ("csv", "xlsx"):
        fmt = "csv"
    dataset = (request.GET.get("dataset") or "matrix").strip().lower()
    if dataset not in ("matrix", "closes"):
        dataset = "matrix"

    # Optional index filter for the closes dataset (repeatable: ?index=A&index=B).
    # Matched case-insensitively on the display label, e.g. "NEPSE Index".
    picked = [i.strip() for i in request.GET.getlist("index") if i and i.strip()]
    picked = [i for i in picked if i.lower() not in ("all", "__all__")]

    closes = None
    try:
        if dataset == "closes":
            closes = build_monthly_closes()
            if picked and closes.get("ok"):
                closes = _filter_closes(closes, picked)
            headers, rows, reason = _closes_table(closes)
        else:
            headers, rows, reason = _seasonal_table()
    except Exception:  # pragma: no cover - defensive
        logger.exception("seasonal export failed")
        return HttpResponse("Unable to build the seasonal export right now.",
                            content_type="text/plain", status=500)
    if headers is None:
        return HttpResponse(reason, content_type="text/plain", status=400)

    stem = "seasonal_monthly_closes" if dataset == "closes" else "seasonal_return"
    if dataset == "closes" and picked:
        stem += "_" + _slug("_".join(closes.get("indices") or []))
    fname = f"{stem}_{_date.today().isoformat()}.{'xlsx' if fmt == 'xlsx' else 'csv'}"

    if fmt == "xlsx":
        from openpyxl import Workbook

        wb = Workbook()
        ws = wb.active
        ws.title = "Monthly Closes" if dataset == "closes" else "Seasonal Return"
        ws.append(headers)
        for row in rows:
            ws.append(row)
        ws.freeze_panes = "A2"

        # Raw closing data alongside: the matrix workbook gets both closes
        # sheets; the closes workbook gets the wide matrix as its second sheet.
        if closes is None:
            try:
                closes = build_monthly_closes()
            except Exception:  # pragma: no cover - extra sheets are best-effort
                logger.exception("seasonal monthly closes failed")
                closes = {"ok": False}
        if closes.get("ok"):
            if dataset == "matrix":
                ch, cr, _ = _closes_table(closes)
                wl = wb.create_sheet("Monthly Closes")
                wl.append(ch)
                for row in cr:
                    wl.append(row)
                wl.freeze_panes = "A2"
            mh, mr = _close_matrix(closes)
            wm = wb.create_sheet("Close Matrix")
            wm.append(mh)
            for row in mr:
                wm.append(row)
            wm.freeze_panes = "D2"
        buf = io.BytesIO()
        wb.save(buf)
        resp = HttpResponse(
            buf.getvalue(),
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        )
        resp["Content-Disposition"] = f'attachment; filename="{fname}"'
        return resp

    class _Echo:
        def write(self, value):
            return value

    writer = csv.writer(_Echo())

    def _gen():
        yield "\ufeff"  # UTF-8 BOM so Excel renders Nepali month names correctly
        yield writer.writerow(headers)
        for row in rows:
            yield writer.writerow(row)

    resp = StreamingHttpResponse(_gen(), content_type="text/csv; charset=utf-8")
    resp["Content-Disposition"] = f'attachment; filename="{fname}"'
    return resp
