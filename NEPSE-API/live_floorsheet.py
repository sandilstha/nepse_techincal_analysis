"""
live_floorsheet.py
==================
Live floorsheet collector: follows NEPSE's floorsheet (/api/nots/nepse-data/floorsheet)
during market hours and keeps every trade in SQLite. NEPSE hides the buyer/seller broker
numbers while the market is open (null until the close, checked 2026-12-15), so intraday
rows carry no brokers. After the close NEPSE publishes them: a broker pass then re-reads the
day's sheet once (about 70 pages, same rate limiter) and fills buyer/seller into the stored
trades, so the day is complete with brokers by about 15:05 instead of waiting for the
official end-of-day floorsheet.

How it stays polite
-------------------
* Every request goes through the client's RateLimiter (one at a time, 1.5 s + random
  0-1.5 s apart, at most 25 a minute, growing cooldown after any error).
* One poll a minute, randomised +/-25 %, so the rhythm is not a fixed clock tick.
* Each poll reads only what is NEW: page 0 sorted newest-first, and the next page only
  if page 0 was entirely new trades. A normal poll is ONE floorsheet request.
* When it starts mid-day it backfills the earlier part of the day slowly, a few pages
  per poll, instead of downloading the whole sheet at once.
* Outside 10:45-15:40 Nepal time it sends nothing (15:10-15:40 only for the broker pass). Inside that window it checks the
  market status every 10 minutes and only polls while the market is (or was today)
  open; after the close it does a final pass to pick up the last trades and stops.
* After an error the next poll waits 2, 4, 8 ... up to 10 minutes.

Sorted newest-first, new trades only push older rows onto LATER pages, so walking the
pages forward can see a row twice (ignored: contract id is the key) but never skips one.

Settings (env vars): LIVE_FS_POLL_SECONDS (60), LIVE_FS_BACKFILL_PAGES (3 per poll),
LIVE_FS_MAX_NEW_PAGES (6), LIVE_FS_DB (data/live_floorsheet.sqlite).
"""

import asyncio
import json
import logging
import os
import random
import sqlite3
import time
from datetime import datetime, timedelta, timezone
from datetime import time as dtime
from pathlib import Path

log = logging.getLogger("live_floorsheet")

NPT = timezone(timedelta(hours=5, minutes=45))      # Nepal has no daylight saving
WINDOW_OPEN, WINDOW_CLOSE = dtime(10, 45), dtime(15, 40)   # 10:45 = pre-open; after ~15:05 only the broker pass
BROKERS_FROM = dtime(15, 0)
CLOSE_WATCH_FROM = dtime(14, 58)   # from here market status is re-checked every poll        # a restart after this with today's trades stored resumes the post-close work
PAGE_SIZE = 500
STATUS_EVERY_S = 600

POLL_SECONDS = float(os.environ.get("LIVE_FS_POLL_SECONDS", 60))
BACKFILL_PAGES = int(os.environ.get("LIVE_FS_BACKFILL_PAGES", 3))
MAX_NEW_PAGES = int(os.environ.get("LIVE_FS_MAX_NEW_PAGES", 6))
BROKER_PAGES = int(os.environ.get("LIVE_FS_BROKER_PAGES", 10))     # pages per cycle in the broker pass
BROKER_SWEEPS = 2                  # full re-reads before giving up on a few rows NEPSE never filled
DB_PATH = os.environ.get("LIVE_FS_DB", str(Path(__file__).parent / "data" / "live_floorsheet.sqlite"))

COLUMNS = ("contract_id", "business_date", "trade_time", "symbol", "security_name", "stock_id",
           "buyer", "seller", "buyer_name", "seller_name", "quantity", "rate", "amount",
           "trade_book_id", "captured_at")

_SCHEMA = """
CREATE TABLE IF NOT EXISTS trades (
    contract_id   INTEGER PRIMARY KEY,
    business_date TEXT NOT NULL,
    trade_time    TEXT,
    symbol        TEXT NOT NULL,
    security_name TEXT,
    stock_id      INTEGER,
    buyer         INTEGER,
    seller        INTEGER,
    buyer_name    TEXT,
    seller_name   TEXT,
    quantity      INTEGER,
    rate          REAL,
    amount        REAL,
    trade_book_id INTEGER,
    captured_at   TEXT
);
CREATE INDEX IF NOT EXISTS ix_trades_day_symbol ON trades (business_date, symbol);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
"""


def _num(v, cast=float):
    try:
        return cast(v) if v not in (None, "") else None
    except (TypeError, ValueError):
        return None


def parse_row(row, captured_at):
    """NEPSE floorsheet row -> tuple in COLUMNS order (None if it has no contract id)."""
    cid = _num(row.get("contractId"), int)
    if cid is None or not row.get("stockSymbol"):
        return None
    return (
        cid, row.get("businessDate"), row.get("tradeTime"), str(row["stockSymbol"]).strip().upper(),
        row.get("securityName"), _num(row.get("stockId"), int),
        _num(row.get("buyerMemberId"), int), _num(row.get("sellerMemberId"), int),
        row.get("buyerBrokerName"), row.get("sellerBrokerName"),
        _num(row.get("contractQuantity"), int), _num(row.get("contractRate")),
        _num(row.get("contractAmount")), _num(row.get("tradeBookId"), int), captured_at,
    )


class LiveFloorsheetCollector:
    def __init__(self, nepse, db_path=DB_PATH):
        self.nepse = nepse
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(db_path, check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript(_SCHEMA)
        self._task = None
        self._reset_day(None)
        self.market_open = None
        self.status_checked = 0.0
        self.failures = 0
        self.info = {"state": "starting", "last_poll": None, "last_new": 0, "last_error": None,
                     "last_error_at": None, "next_poll": None, "polls": 0}

    # ── day state ──────────────────────────────────────────────────────────
    def _reset_day(self, day):
        self.day = day
        self.newest = None                # highest contract id seen today
        self.total_pages = None
        self.backfill_page = 1            # next older page to read
        self.backfill_done = False
        self.seen_open = False            # market seen open today
        self.final_done = False           # post-close pass finished
        self.broker_page = 0              # next page of the post-close broker pass
        self.broker_sweeps = 0
        self.brokers_done = False
        if day:
            row = self.db.execute("SELECT MAX(contract_id) FROM trades WHERE business_date=?", (day,)).fetchone()
            self.newest = row[0]          # resume after a restart without re-reading
            self.backfill_done = self._meta(f"backfill_done:{day}") == "1"
            self.brokers_done = self._meta(f"brokers_done:{day}") == "1"

    def _meta(self, key, value=None):
        if value is None:
            row = self.db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
            return row[0] if row else None
        self.db.execute("INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)", (key, value))
        self.db.commit()

    # ── lifecycle ──────────────────────────────────────────────────────────
    def start(self):
        if self._task is None:
            self._task = asyncio.create_task(self._run(), name="live-floorsheet")

    async def stop(self):
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self.db.close()

    async def _run(self):
        await asyncio.sleep(random.uniform(3, 10))
        while True:
            try:
                delay = await self._cycle()
            except asyncio.CancelledError:
                raise
            except Exception as exc:                       # never let the loop die
                self.failures += 1
                self.info.update(last_error=f"{type(exc).__name__}: {exc}"[:300],
                                 last_error_at=datetime.now(NPT).isoformat(timespec="seconds"))
                log.warning("live floorsheet poll failed (%s): %s", self.failures, exc)
                delay = min(600.0, POLL_SECONDS * 2 ** self.failures) * random.uniform(0.8, 1.2)
            self.info["next_poll"] = (datetime.now(NPT) + timedelta(seconds=delay)).isoformat(timespec="seconds")
            await asyncio.sleep(delay)

    def _jittered(self):
        return POLL_SECONDS * random.uniform(0.75, 1.25)

    @staticmethod
    def _until_window(now):
        start = now.replace(hour=WINDOW_OPEN.hour, minute=WINDOW_OPEN.minute, second=0, microsecond=0)
        if now.time() > WINDOW_CLOSE:
            start += timedelta(days=1)
        # wake at least every 30 min so a changed clock or setting is picked up
        return min(1800.0, max(30.0, (start - now).total_seconds())) + random.uniform(0, 20)

    async def _cycle(self):
        now = datetime.now(NPT)
        if not (WINDOW_OPEN <= now.time() <= WINDOW_CLOSE):
            self.info["state"] = "outside market hours"
            if self.day and self.day != now.date().isoformat():
                self.seen_open = self.final_done = False
            return self._until_window(now)

        today = now.date().isoformat()
        if self.day != today and self.seen_open and self.final_done:
            self.seen_open = self.final_done = False        # new calendar day

        # Every 10 min normally; every poll around the close, so the broker pass starts at ~15:01.
        every = 50 if now.time() >= CLOSE_WATCH_FROM else STATUS_EVERY_S
        if self.market_open is None or time.monotonic() - self.status_checked > every:
            status = await self.nepse.getMarketStatus()
            self.market_open = str((status or {}).get("isOpen", "")).upper() not in ("CLOSE", "CLOSED", "")
            self.status_checked = time.monotonic()
            if self.market_open:
                self.seen_open = True

        if not self.market_open and not self.seen_open and now.time() >= BROKERS_FROM \
                and self.db.execute("SELECT 1 FROM trades WHERE business_date=? LIMIT 1", (today,)).fetchone():
            # Restarted after the close: today's trades are here, so finish the day.
            if self.day != today:
                self._reset_day(today)
            self.seen_open = True
        if not self.market_open and not self.seen_open:
            self.info["state"] = "waiting for the market to open"
            return min(300.0, STATUS_EVERY_S) * random.uniform(0.8, 1.2)
        if not self.market_open and self.final_done and not self.brokers_done:
            delay = await self._broker_pass()
            self.failures = 0
            return delay
        if not self.market_open and self.final_done:
            self.info["state"] = "closed - today's floorsheet complete with brokers"
            return self._until_window(now.replace(hour=WINDOW_CLOSE.hour, minute=WINDOW_CLOSE.minute) + timedelta(minutes=1))

        added = await self._poll()
        self.failures = 0
        if not self.market_open:
            # Final pass after the close: done once nothing new arrives and the
            # backfill has reached the first trade of the day.
            self.final_done = added == 0 and self.backfill_done
            self.status_checked = 0.0                          # re-check status next time
            self.info["state"] = "market closed - final pass" if not self.final_done else "closed - today's floorsheet complete"
        else:
            self.info["state"] = "live" if self.backfill_done else "live - backfilling earlier trades"
        return self._jittered()

    # ── fetching ───────────────────────────────────────────────────────────
    async def _page(self, page):
        url = f"{self.nepse.api_end_points['floor_sheet']}?&size={PAGE_SIZE}&sort=contractId,desc&page={page}"
        sheet = await self.nepse.requestPOSTAPI(url=url, payload_generator=self.nepse.getPOSTPayloadIDForFloorSheet)
        fs = (sheet or {}).get("floorsheets") or {}
        return fs.get("content") or [], int(fs.get("totalPages") or 0)

    def _store(self, rows):
        now = datetime.now(NPT).isoformat(timespec="seconds")
        vals = [v for v in (parse_row(r, now) for r in rows) if v]
        if not vals:
            return 0
        cur = self.db.executemany(
            f"INSERT OR IGNORE INTO trades ({', '.join(COLUMNS)}) VALUES ({', '.join('?' * len(COLUMNS))})", vals)
        self.db.commit()
        return cur.rowcount

    async def _poll(self):
        rows, total = await self._page(0)
        self.info["polls"] += 1
        self.info["last_poll"] = datetime.now(NPT).isoformat(timespec="seconds")
        if not rows:                       # NEPSE sometimes serves an empty page; try next poll
            self.info["last_new"] = 0
            return 0
        day = rows[0].get("businessDate")
        if day != self.day:
            seen_open, final_done = self.seen_open, self.final_done
            self._reset_day(day)
            self.seen_open, self.final_done = seen_open, final_done

        known = self.newest
        ids = [r.get("contractId") for r in rows if r.get("contractId") is not None]
        added = self._store(rows)
        page = 1
        reached = known is None or min(ids) <= known
        while not reached and page < min(total, MAX_NEW_PAGES):
            more, total = await self._page(page)
            if not more:
                break
            added += self._store(more)
            reached = min(r["contractId"] for r in more if r.get("contractId") is not None) <= known
            page += 1
        if not reached and page < total:
            # Fell behind by more than MAX_NEW_PAGES (an outage): let the backfill
            # walk from here to the first trade of the day to close the gap.
            self.backfill_page, self.backfill_done = page, False
        if known is None:                  # first poll of the day: earlier pages still to read
            self.backfill_page, self.backfill_done = 1, total <= 1
        self.newest = max([i for i in ids if i is not None] + ([known] if known else []))
        self.total_pages = total

        for _ in range(BACKFILL_PAGES):
            if self.backfill_done:
                break
            if self.backfill_page >= (self.total_pages or 0):
                self.backfill_done = True
                break
            older, total = await self._page(self.backfill_page)
            if not older:
                break                      # empty page: retry it next poll
            added += self._store(older)
            self.total_pages = total
            self.backfill_page += 1
        if not self.backfill_done and self.backfill_page >= (self.total_pages or 0):
            self.backfill_done = True
        self._meta(f"backfill_done:{self.day}", "1" if self.backfill_done else "0")
        self.info["last_new"] = added
        return added

    # ── after the close: fill in the broker numbers ───────────────────────
    def _fill_brokers(self, rows):
        vals = [(_num(r.get("buyerMemberId"), int), _num(r.get("sellerMemberId"), int),
                 r.get("buyerBrokerName"), r.get("sellerBrokerName"), _num(r.get("contractId"), int))
                for r in rows if r.get("buyerMemberId") is not None or r.get("sellerMemberId") is not None]
        if not vals:
            return 0
        cur = self.db.executemany(
            "UPDATE trades SET buyer=?, seller=?, buyer_name=?, seller_name=? "
            "WHERE contract_id=? AND buyer IS NULL AND seller IS NULL", vals)
        self.db.commit()
        return cur.rowcount

    def missing_brokers(self, day):
        return self.db.execute("SELECT COUNT(*) FROM trades WHERE business_date=? AND buyer IS NULL AND seller IS NULL",
                               (day,)).fetchone()[0] if day else 0

    async def _broker_pass(self):
        """Read BROKER_PAGES pages of the closed day's sheet and fill buyer/seller in."""
        filled = 0
        for _ in range(BROKER_PAGES):
            rows, total = await self._page(self.broker_page)
            self.info["last_poll"] = datetime.now(NPT).isoformat(timespec="seconds")
            if not rows:
                break                                      # empty page: retry it next cycle
            if self.broker_page == 0 and all(r.get("buyerMemberId") is None for r in rows):
                self.info["state"] = "closed - waiting for NEPSE to publish broker numbers"
                return self._jittered()
            self._store(rows)                              # any trade still missing
            filled += self._fill_brokers(rows)
            self.broker_page += 1
            if self.broker_page >= total:
                self.broker_sweeps += 1
                if not self.missing_brokers(self.day) or self.broker_sweeps >= BROKER_SWEEPS:
                    self.brokers_done = True
                    self._meta(f"brokers_done:{self.day}", "1")
                    break
                self.broker_page = 0                      # a few rows still open: one more sweep
        self.info["last_new"] = filled
        self.info["state"] = ("closed - today's floorsheet complete with brokers" if self.brokers_done
                              else f"closed - filling in broker numbers (page {self.broker_page})")
        return random.uniform(4, 8)

    # ── reading ────────────────────────────────────────────────────────────
    def latest_day(self):
        row = self.db.execute("SELECT MAX(business_date) FROM trades").fetchone()
        return row[0]

    def complete_for(self, day):
        """True when ``day``'s floorsheet is fully captured (market closed, final pass done)."""
        return bool(day and day == self.day and self.final_done)

    def query(self, business_date=None, symbol=None, buyer=None, seller=None,
              after_contract=None, limit=500, newest_first=False):
        day = business_date or self.latest_day()
        if not day:
            return {"business_date": None, "count": 0, "rows": [], "next_after_contract": None}
        where, params = ["business_date = ?"], [day]
        for col, val in (("symbol", symbol and symbol.upper()), ("buyer", buyer), ("seller", seller)):
            if val not in (None, ""):
                where.append(f"{col} = ?")
                params.append(val)
        if after_contract is not None:
            where.append("contract_id > ?")
            params.append(after_contract)
        sql = (f"SELECT {', '.join(COLUMNS[:-1])} FROM trades WHERE {' AND '.join(where)} "
               f"ORDER BY contract_id {'DESC' if newest_first else 'ASC'} LIMIT ?")
        rows = [dict(r) for r in self.db.execute(sql, params + [limit]).fetchall()]
        total = self.db.execute(f"SELECT COUNT(*) FROM trades WHERE {' AND '.join(where[:-1] if after_contract is not None else where)}",
                                params[:-1] if after_contract is not None else params).fetchone()[0]
        nxt = max((r["contract_id"] for r in rows), default=after_contract)
        return {"business_date": day, "count": len(rows), "total_matching": total,
                "rows": rows, "next_after_contract": nxt}

    def status(self):
        day = self.day or self.latest_day()
        stored = self.db.execute("SELECT COUNT(*), MIN(trade_time), MAX(trade_time) FROM trades WHERE business_date=?",
                                 (day,)).fetchone() if day else (0, None, None)
        return {
            **self.info,
            "business_date": day,
            "trades_stored": stored[0], "first_trade_time": stored[1], "last_trade_time": stored[2],
            "newest_contract": self.newest,
            "market_open": self.market_open,
            "backfill": {"done": self.backfill_done, "next_page": self.backfill_page, "total_pages": self.total_pages},
            "complete": self.complete_for(day),
            "brokers_done": bool(day and day == self.day and self.brokers_done),
            "trades_without_brokers": self.missing_brokers(day),
            "settings": {"poll_seconds": POLL_SECONDS, "backfill_pages_per_poll": BACKFILL_PAGES,
                         "max_new_pages_per_poll": MAX_NEW_PAGES, "window": f"{WINDOW_OPEN:%H:%M}-{WINDOW_CLOSE:%H:%M} NPT"},
            "rate_limiter": self.nepse.rate_limiter.snapshot(),
        }

    def as_nepse_rows(self, day):
        """Stored trades in NEPSE's own field names (for /FloorSheet)."""
        out = []
        for r in self.db.execute(f"SELECT {', '.join(COLUMNS[:-1])} FROM trades WHERE business_date=? "
                                 "ORDER BY contract_id DESC", (day,)):
            out.append({"contractId": r["contract_id"], "businessDate": r["business_date"], "tradeTime": r["trade_time"],
                        "stockSymbol": r["symbol"], "securityName": r["security_name"], "stockId": r["stock_id"],
                        "buyerMemberId": r["buyer"], "sellerMemberId": r["seller"],
                        "buyerBrokerName": r["buyer_name"], "sellerBrokerName": r["seller_name"],
                        "contractQuantity": r["quantity"], "contractRate": r["rate"], "contractAmount": r["amount"],
                        "tradeBookId": r["trade_book_id"]})
        return out
