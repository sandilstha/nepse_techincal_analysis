"""NEPSE Floorsheet API — FastAPI + DuckDB over the sandil716/Nepse_Floorsheet parquet.

On startup the dataset is downloaded to DATA_DIR (only changed files on later
refreshes) and a background thread re-checks the dataset every REFRESH_MINUTES,
so a new day pushed by the platform's market_close_sync shows up automatically.

Set LOCAL_DATA=<folder with data/YYYY/*.parquet> to skip the download (local dev).
"""
import os
import threading
import time
from datetime import date
from pathlib import Path
from typing import Optional

import duckdb
from fastapi import FastAPI, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse

REPO_ID = os.environ.get("DATASET_REPO", "sandil716/Nepse_Floorsheet")
DATA_DIR = Path(os.environ.get("LOCAL_DATA") or os.environ.get("DATA_DIR",
                Path.home() / "dataset"))
REFRESH_MINUTES = int(os.environ.get("REFRESH_MINUTES", "30"))
MAX_LIMIT = 10_000

state = {"sha": None, "last_check": None, "last_update": None, "ready": False, "error": None}
con = duckdb.connect()
con.execute("SET threads TO 4")

# Numeric columns come out as DOUBLE / text so the JSON is plain numbers and strings.
SELECT_TRADE = """
    id, contract_no, CAST(business_date AS VARCHAR) AS business_date,
    CAST(trade_time AS VARCHAR) AS trade_time, stock_symbol, sector, buyer, seller,
    quantity, CAST(rate AS DOUBLE) AS rate, CAST(amount AS DOUBLE) AS amount
"""


def _build_view():
    glob = (DATA_DIR / "data" / "*" / "*.parquet").as_posix()
    con.execute(f"CREATE OR REPLACE VIEW trades AS SELECT * FROM read_parquet('{glob}')")
    state["ready"] = True


def _sync_dataset(force=False):
    """Download/refresh the parquet from the Hub. Returns True if anything changed."""
    if os.environ.get("LOCAL_DATA"):
        return False
    from huggingface_hub import HfApi, snapshot_download
    sha = HfApi().dataset_info(REPO_ID).sha
    state["last_check"] = time.strftime("%Y-%m-%d %H:%M:%S UTC", time.gmtime())
    if sha == state["sha"] and not force:
        return False
    snapshot_download(REPO_ID, repo_type="dataset", local_dir=str(DATA_DIR),
                      allow_patterns=["data/**/*.parquet"])
    state["sha"] = sha
    state["last_update"] = state["last_check"]
    return True


def _refresher():
    while True:
        time.sleep(REFRESH_MINUTES * 60)
        try:
            _sync_dataset()
            state["error"] = None
        except Exception as exc:  # keep serving the data we have
            state["error"] = f"refresh failed: {exc}"


def _startup():
    try:
        _sync_dataset(force=True)
        _build_view()
    except Exception as exc:
        state["error"] = f"startup failed: {exc}"
    threading.Thread(target=_refresher, daemon=True).start()


app = FastAPI(
    title="NEPSE Floorsheet API",
    version="1.0",
    description=(
        "Trade-level floorsheet of the Nepal Stock Exchange (one row per executed trade), "
        f"served from the Hugging Face dataset [{REPO_ID}](https://huggingface.co/datasets/{REPO_ID}). "
        "Dates are YYYY-MM-DD. Amounts in NPR."
    ),
)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["GET"], allow_headers=["*"])
threading.Thread(target=_startup, daemon=True).start()


def q(sql, params=()):
    if not state["ready"]:
        raise HTTPException(503, state["error"] or "Dataset is still loading, try again shortly.")
    cur = con.cursor()
    try:
        res = cur.execute(sql, list(params))
        cols = [d[0] for d in res.description]
        return [dict(zip(cols, row)) for row in res.fetchall()]
    finally:
        cur.close()


def where(start=None, end=None, d=None, symbol=None, buyer=None, seller=None, broker=None,
          sector=None):
    """Build a WHERE clause + params from the common filters."""
    parts, params = [], []
    if d:
        start = end = d
    if start:
        parts.append("business_date >= ?"); params.append(start)
    if end:
        parts.append("business_date <= ?"); params.append(end)
    if symbol:
        parts.append("stock_symbol = ?"); params.append(symbol.upper())
    if sector:
        parts.append("sector = ?"); params.append(sector)
    if buyer is not None:
        parts.append("buyer = ?"); params.append(buyer)
    if seller is not None:
        parts.append("seller = ?"); params.append(seller)
    if broker is not None:
        parts.append("(buyer = ? OR seller = ?)"); params += [broker, broker]
    return ("WHERE " + " AND ".join(parts)) if parts else "", params


def latest_date():
    return q("SELECT CAST(MAX(business_date) AS VARCHAR) AS d FROM trades")[0]["d"]


# ── meta ────────────────────────────────────────────────────────────────────

@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/docs")


@app.get("/health", tags=["meta"])
def health():
    """Service status and dataset version."""
    info = dict(state)
    if state["ready"]:
        info.update(q("""SELECT CAST(MIN(business_date) AS VARCHAR) AS first_date,
                                CAST(MAX(business_date) AS VARCHAR) AS last_date,
                                COUNT(*) AS trades FROM trades""")[0])
    return info


@app.get("/dates", tags=["meta"])
def dates(start: Optional[date] = None, end: Optional[date] = None):
    """Trading days with trade count and turnover."""
    w, p = where(start, end)
    return q(f"""SELECT CAST(business_date AS VARCHAR) AS date, COUNT(*) AS trades,
                        SUM(quantity) AS quantity, CAST(SUM(amount) AS DOUBLE) AS turnover
                 FROM trades {w} GROUP BY business_date ORDER BY business_date DESC""", p)


@app.get("/symbols", tags=["meta"])
def symbols(d: Optional[date] = Query(None, alias="date", description="Defaults to latest day")):
    """Symbols traded on a day, with sector."""
    d = d or latest_date()
    return q("""SELECT stock_symbol AS symbol, ANY_VALUE(sector) AS sector, COUNT(*) AS trades
                FROM trades WHERE business_date = ? GROUP BY stock_symbol ORDER BY symbol""", [d])


# ── trades ──────────────────────────────────────────────────────────────────

@app.get("/floorsheet", tags=["trades"])
def floorsheet(
    d: Optional[date] = Query(None, alias="date", description="Single day (overrides start/end)"),
    start: Optional[date] = None,
    end: Optional[date] = None,
    symbol: Optional[str] = None,
    buyer: Optional[int] = Query(None, description="Buyer broker number"),
    seller: Optional[int] = Query(None, description="Seller broker number"),
    broker: Optional[int] = Query(None, description="Broker on either side"),
    sector: Optional[str] = None,
    limit: int = Query(500, ge=1, le=MAX_LIMIT),
    offset: int = Query(0, ge=0),
):
    """Raw trades, newest first. With no date filter, defaults to the latest trading day."""
    if not (d or start or end):
        d = latest_date()
    w, p = where(start, end, d, symbol, buyer, seller, broker, sector)
    total = q(f"SELECT COUNT(*) AS n FROM trades {w}", p)[0]["n"]
    rows = q(f"""SELECT {SELECT_TRADE} FROM trades {w}
                 ORDER BY business_date DESC, trade_time DESC NULLS LAST, id DESC
                 LIMIT ? OFFSET ?""", p + [limit, offset])
    return {"total": total, "limit": limit, "offset": offset, "trades": rows}


@app.get("/trade/{trade_id}", tags=["trades"])
def trade(trade_id: int):
    """A single trade by its exchange id."""
    rows = q(f"SELECT {SELECT_TRADE} FROM trades WHERE id = ?", [trade_id])
    if not rows:
        raise HTTPException(404, "trade not found")
    return rows[0]


# ── aggregates ──────────────────────────────────────────────────────────────

@app.get("/summary", tags=["aggregates"])
def summary(d: Optional[date] = Query(None, alias="date", description="Defaults to latest day"),
            sector: Optional[str] = None):
    """Per-symbol summary for one day: open/high/low/close/VWAP from trades, volume, turnover."""
    d = d or latest_date()
    w, p = where(d=d, sector=sector)
    return q(f"""
        SELECT stock_symbol AS symbol, ANY_VALUE(sector) AS sector, COUNT(*) AS trades,
               SUM(quantity) AS quantity, CAST(SUM(amount) AS DOUBLE) AS turnover,
               CAST(ARG_MIN(rate, (trade_time, id)) AS DOUBLE) AS open,
               CAST(MAX(rate) AS DOUBLE) AS high, CAST(MIN(rate) AS DOUBLE) AS low,
               CAST(ARG_MAX(rate, (trade_time, id)) AS DOUBLE) AS close,
               ROUND(SUM(amount) / NULLIF(SUM(quantity), 0), 2) AS vwap
        FROM trades {w} GROUP BY stock_symbol ORDER BY turnover DESC""", p)


@app.get("/symbol/{symbol}/daily", tags=["aggregates"])
def symbol_daily(symbol: str, start: Optional[date] = None, end: Optional[date] = None):
    """Daily OHLC / VWAP / volume series for one symbol, built from its trades."""
    w, p = where(start, end, symbol=symbol)
    return q(f"""
        SELECT CAST(business_date AS VARCHAR) AS date, COUNT(*) AS trades,
               SUM(quantity) AS quantity, CAST(SUM(amount) AS DOUBLE) AS turnover,
               CAST(ARG_MIN(rate, (trade_time, id)) AS DOUBLE) AS open,
               CAST(MAX(rate) AS DOUBLE) AS high, CAST(MIN(rate) AS DOUBLE) AS low,
               CAST(ARG_MAX(rate, (trade_time, id)) AS DOUBLE) AS close,
               ROUND(SUM(amount) / NULLIF(SUM(quantity), 0), 2) AS vwap
        FROM trades {w} GROUP BY business_date ORDER BY business_date""", p)


@app.get("/brokers", tags=["aggregates"])
def brokers(
    d: Optional[date] = Query(None, alias="date", description="Single day (overrides start/end)"),
    start: Optional[date] = None,
    end: Optional[date] = None,
    symbol: Optional[str] = None,
    limit: int = Query(100, ge=1, le=1000),
):
    """Broker buy / sell / net quantity and amount, sorted by net buy amount.
    Defaults to the latest day when no date is given."""
    if not (d or start or end):
        d = latest_date()
    w, p = where(start, end, d, symbol)
    return q(f"""
        WITH t AS (SELECT * FROM trades {w}),
        b AS (SELECT buyer AS broker, SUM(quantity) AS qty, SUM(amount) AS amt, COUNT(*) AS n
              FROM t GROUP BY buyer),
        s AS (SELECT seller AS broker, SUM(quantity) AS qty, SUM(amount) AS amt, COUNT(*) AS n
              FROM t GROUP BY seller)
        SELECT COALESCE(b.broker, s.broker) AS broker,
               COALESCE(b.qty, 0) AS buy_qty, COALESCE(s.qty, 0) AS sell_qty,
               COALESCE(b.qty, 0) - COALESCE(s.qty, 0) AS net_qty,
               CAST(COALESCE(b.amt, 0) AS DOUBLE) AS buy_amount,
               CAST(COALESCE(s.amt, 0) AS DOUBLE) AS sell_amount,
               CAST(COALESCE(b.amt, 0) - COALESCE(s.amt, 0) AS DOUBLE) AS net_amount,
               COALESCE(b.n, 0) AS buy_trades, COALESCE(s.n, 0) AS sell_trades
        FROM b FULL OUTER JOIN s ON b.broker = s.broker
        WHERE COALESCE(b.broker, s.broker) IS NOT NULL
        ORDER BY net_amount DESC LIMIT ?""", p + [limit])


@app.get("/broker/{broker_id}", tags=["aggregates"])
def broker_detail(
    broker_id: int,
    d: Optional[date] = Query(None, alias="date", description="Single day (overrides start/end)"),
    start: Optional[date] = None,
    end: Optional[date] = None,
    limit: int = Query(100, ge=1, le=1000),
):
    """One broker's buy / sell / net by symbol. Defaults to the latest day."""
    if not (d or start or end):
        d = latest_date()
    w, p = where(start, end, d, broker=broker_id)
    return q(f"""
        SELECT stock_symbol AS symbol,
               SUM(CASE WHEN buyer = ? THEN quantity ELSE 0 END) AS buy_qty,
               SUM(CASE WHEN seller = ? THEN quantity ELSE 0 END) AS sell_qty,
               SUM(CASE WHEN buyer = ? THEN quantity ELSE 0 END)
                 - SUM(CASE WHEN seller = ? THEN quantity ELSE 0 END) AS net_qty,
               CAST(SUM(CASE WHEN buyer = ? THEN amount ELSE 0 END) AS DOUBLE) AS buy_amount,
               CAST(SUM(CASE WHEN seller = ? THEN amount ELSE 0 END) AS DOUBLE) AS sell_amount,
               CAST(SUM(CASE WHEN buyer = ? THEN amount ELSE 0 END)
                 - SUM(CASE WHEN seller = ? THEN amount ELSE 0 END) AS DOUBLE) AS net_amount
        FROM trades {w} GROUP BY stock_symbol
        ORDER BY ABS(net_amount) DESC LIMIT ?""", [broker_id] * 8 + p + [limit])
