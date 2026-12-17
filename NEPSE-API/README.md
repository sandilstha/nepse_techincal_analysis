# NEPSE API

An unofficial REST wrapper around the [Nepal Stock Exchange](https://www.nepalstock.com)
(`nepalstock.com`) data feeds, built with **FastAPI**. It handles NEPSE's token
auth, WASM-based request signing, and dummy-ID dance for you, and exposes the
whole thing as plain JSON over HTTP.

- **`main.py`** — the FastAPI server (all HTTP endpoints).
- **`nepse_combined.py`** — the NEPSE client library (auth, signing, requests).
- **`news_utils.py`** — HTML cleaning, classification, and pagination for news feeds.
- **`data/`** — runtime data files (`API_ENDPOINTS.json`, `HEADERS.json`,
  `DUMMY_DATA.json`, `css.wasm`).

---

## Quick start

```bash
# 1. install dependencies
pip install -r requirements.txt

# 2. run the server
uvicorn main:app --host 0.0.0.0 --port 7000
#   or: python main.py   (also serves on :7000)
```

Then open:

- **Swagger UI** — http://localhost:7000/docs
- **ReDoc** — http://localhost:7000/redoc
- **Endpoint index (JSON)** — http://localhost:7000/

```bash
curl http://localhost:7000/MarketStatus
curl "http://localhost:7000/CompanyDetails?symbol=NABIL"
```

### Notes & conventions

- **Paths are case-insensitive.** `/FloorSheet`, `/floorsheet`, and `/FLOORSHEET`
  all resolve to the same handler.
- **TLS:** `nepalstock.com` sometimes serves a cert chain the local trust store
  rejects, so certificate verification is **off by default**. Set the env var
  `NEPSE_TLS_VERIFY=true` to force it on.
- **`symbol` is case-insensitive** and is upper-cased server-side (`nabil` → `NABIL`).
- **Live-only data:** several feeds (live market, market depth, top gainers, etc.)
  only return data while the market is **open**; off-hours they may be empty or
  return the previous trading day's close.
- All money values are in **NPR**; quantities are share counts.

---

## Error responses

The library's upstream errors are mapped to clean HTTP status codes. Error
bodies always have the shape `{"detail": "<message>"}`.

| Status | Meaning |
|--------|---------|
| `200`  | Success |
| `400`  | NEPSE rejected the request (bad parameters) |
| `401`  | NEPSE access token expired |
| `404`  | Unknown symbol, or no data on file (e.g. no logo, market depth while closed) |
| `502`  | NEPSE returned an invalid response |
| `503`  | NEPSE network error |
| `500`  | Unexpected server error |

---

## Endpoint reference

All endpoints are **`GET`**. Some are backed by upstream `POST` calls, but that
is hidden from you — the API is GET-only.

Legend for the **Response** column: `[ {…} ]` = JSON array of objects,
`{…}` = JSON object, `{content:[…]}` = Spring-style paged envelope.

### Meta

| Endpoint | Query params | Response | Description |
|----------|--------------|----------|-------------|
| `/` | — | `{name, docs, endpoints[]}` | Lists every available endpoint path. |
| `/docs` | — | HTML | Swagger UI. |
| `/redoc` | — | HTML | ReDoc. |
| `/openapi.json` | — | `{…}` | OpenAPI schema. |

### Market status & summary

| Endpoint | Query params | Response | Description |
|----------|--------------|----------|-------------|
| `/MarketStatus` | — | `{isOpen, asOf, id}` | Whether the market is open/closed right now. |
| `/IsNepseOpen` | — | `{isOpen, asOf, id}` | Same payload as `/MarketStatus`. |
| `/Summary` | — | `[ {detail, value} ]` | Day totals: turnover, traded shares, transactions, scrips traded. |
| `/PriceVolume` | — | `[ {…} ]` | Per-security last price, volume, % change. |
| `/SupplyDemand` | — | `{supplyList[], demandList[]}` | Top supply & demand by order quantity. |
| `/LiveMarket` | — | `[ {…} ]` | Live per-security OHLC, LTP, volume (open-market only). |

<details>
<summary>Sample shapes</summary>

```jsonc
// GET /MarketStatus
{ "isOpen": "OPEN", "asOf": "2026-06-15T11:22:59.366062", "id": 80 }

// GET /Summary
[
  { "detail": "Total Turnover Rs:",   "value": 541328969.35 },
  { "detail": "Total Traded Shares",  "value": 2169643.0 },
  { "detail": "Total Transactions",   "value": 6052.0 },
  { "detail": "Total Scrips Traded",  "value": 272.0 }
]

// GET /PriceVolume  (one element)
{
  "securityId": "397", "securityName": "Agricultural Development Bank Limited",
  "symbol": "ADBL", "indexId": 58, "totalTradeQuantity": 153,
  "lastTradedPrice": 312.9, "percentageChange": 0.968, "previousClose": 309.9,
  "closePrice": null
}

// GET /SupplyDemand
{
  "supplyList": [ { "totalQuantity": 646230, "totalOrder": 4, "securityId": 9257, "symbol": "MBLEF", "securityName": "MBL Equity Fund" } ],
  "demandList": [ { "totalQuantity": 568100, "totalOrder": 7, "securityId": 8106, "symbol": "GIBF1", "securityName": "Global IME Balanced Fund-1" } ]
}

// GET /LiveMarket  (one element)
{
  "securityId": "134", "securityName": "Himalayan Bank Limited", "symbol": "HBL",
  "indexId": 58, "openPrice": 200.0, "highPrice": 202.0, "lowPrice": 197.1,
  "totalTradeQuantity": 2655, "totalTradeValue": 525759.5, "lastTradedPrice": 197.1,
  "percentageChange": -0.5, "lastUpdatedDateTime": "2026-06-15 11:24:00.24663",
  "lastTradedVolume": 10, "previousClose": 198.1, "averageTradedPrice": 198.03
}
```
</details>

### Top ten / gainers / losers

| Endpoint | Query params | Response | Description |
|----------|--------------|----------|-------------|
| `/TopTenTradeScrips` | — | `[ {symbol, shareTraded, closingPrice, securityName, securityId} ]` | Most-traded by share volume. |
| `/TopTenTransactionScrips` | — | `[ {securityId, totalTrades, lastTradedPrice, securityName, symbol} ]` | Most transactions. |
| `/TopTenTurnoverScrips` | — | `[ {symbol, turnover, closingPrice, securityName, securityId} ]` | Highest turnover (NPR). |
| `/TopGainers` | — | `[ {symbol, ltp, cp, pointChange, percentageChange, securityName, securityId} ]` | Biggest % gainers. |
| `/TopLosers` | — | `[ {symbol, ltp, cp, pointChange, percentageChange, securityName, securityId} ]` | Biggest % losers. |

<details>
<summary>Sample shapes</summary>

```jsonc
// GET /TopGainers  (one element)
{
  "symbol": "SOPL", "ltp": 611.4, "cp": null, "pointChange": 79.7,
  "percentageChange": 14.99, "securityName": "Sopan Pharmaceuticals Limited",
  "securityId": 9336
}
```
</details>

### Indices

| Endpoint | Query params | Response | Description |
|----------|--------------|----------|-------------|
| `/NepseIndex` | — | `[ {index, close, high, low, change, perChange, …} ]` | The NEPSE headline indices (NEPSE, Sensitive, Float, Sensitive Float). |
| `/NepseSubIndices` | — | `[ {id, index, change, perChange, currentValue} ]` | All 13 sector sub-indices. |

<details>
<summary>Sample shapes</summary>

```jsonc
// GET /NepseIndex  (one element)
{
  "id": 63, "index": "Sensitive Float Index", "generatedTime": "2026-06-15T11:23:58.18",
  "close": 158.01, "high": 158.8752, "low": 157.8836, "previousClose": 158.0091,
  "change": -0.12, "perChange": -0.07, "fiftyTwoWeekHigh": 177.31,
  "fiftyTwoWeekLow": 147.61, "currentValue": 157.88
}

// GET /NepseSubIndices  (one element)
{ "id": 51, "index": "Banking SubIndex", "change": 1.03, "perChange": 0.07, "currentValue": 1441.01 }
```
</details>

### Daily index graphs

All return a time-series the same way: `[ [unixTime, value], … ]` for the index
graphs, and a list of trade points for the per-scrip graph. Times are **Unix
epoch seconds**.

| Endpoint | Query params | Description |
|----------|--------------|-------------|
| `/DailyNepseIndexGraph` | — | NEPSE index intraday graph. |
| `/DailySensitiveIndexGraph` | — | Sensitive index graph. |
| `/DailyFloatIndexGraph` | — | Float index graph. |
| `/DailySensitiveFloatIndexGraph` | — | Sensitive Float index graph. |
| `/DailyBankSubindexGraph` | — | Banking sub-index graph. |
| `/DailyDevelopmentBankSubindexGraph` | — | Development Bank sub-index graph. |
| `/DailyFinanceSubindexGraph` | — | Finance sub-index graph. |
| `/DailyHotelTourismSubindexGraph` | — | Hotels & Tourism sub-index graph. |
| `/DailyHydroSubindexGraph` | — | Hydropower sub-index graph. |
| `/DailyInvestmentSubindexGraph` | — | Investment sub-index graph. |
| `/DailyLifeInsuranceSubindexGraph` | — | Life Insurance sub-index graph. |
| `/DailyManufacturingSubindexGraph` | — | Manufacturing & Processing sub-index graph. |
| `/DailyMicrofinanceSubindexGraph` | — | Microfinance sub-index graph. |
| `/DailyMutualfundSubindexGraph` | — | Mutual Fund sub-index graph. |
| `/DailyNonLifeInsuranceSubindexGraph` | — | Non-Life Insurance sub-index graph. |
| `/DailyOthersSubindexGraph` | — | Others sub-index graph. |
| `/DailyTradingSubindexGraph` | — | Trading sub-index graph. |

<details>
<summary>Sample shapes</summary>

```jsonc
// GET /DailyNepseIndexGraph   ->  [ [unixSeconds, indexValue], ... ]
[ [1781499900, 2701.34], [1781499960, 2701.51], ... ]
```
</details>

### Companies & securities

| Endpoint | Query params | Response | Description |
|----------|--------------|----------|-------------|
| `/CompanyList` | — | `[ {id, companyName, symbol, securityName, status, sectorName, …} ]` | All listed companies (incl. delisted; excludes promoter shares). |
| `/SecurityList` | — | `[ {id, symbol, securityName, name, activeStatus} ]` | All tradable securities (incl. promoter shares). |
| `/SectorScrips` | — | `{ "<Sector>": [symbols…], … }` | Symbols grouped by sector. |
| `/CompanyIDKeyMap` | `force_update` (bool) | `{ "<SYMBOL>": id, … }` | Symbol → company id map. |
| `/SecurityIDKeyMap` | `force_update` (bool) | `{ "<SYMBOL>": id, … }` | Symbol → security id map. |
| `/CompanyDetails` | `symbol` *(req)* | `{security{…}, securityDailyTradeDto{…}, …}` | Full company + latest daily trade detail. |
| `/CompanyProfile` | `symbol` *(req)* | `{companyName, companyProfile, logoFilePath, …}` | Company profile (description, address, contacts, logo path). |
| `/CompanyLogo` | `symbol` *(req)* | **image bytes** | The company logo image (`Content-Type: image/*`). 404 if none on file. |
| `/BoardOfDirectors` | `symbol` *(req)* | `[ {firstName, middleName, lastName, designation, memberPhotoPath, description} ]` | Board members. |
| `/BoardOfDirectorsImage` | `symbol` *(req)*, `index` (int, default 0) | **image bytes** | Photo of the board member at `index`. |
| `/corporate-actions` | `symbol` *(req)* | `[ {activeStatus, fiscalYear, bonusPercentage, ratioNum, ratioDen, …} ]` | Bonus/right/dividend history. |
| `/financials` | `symbol` *(req)* | `[ {fiscalReport{…}, applicationDocumentDetailsList[{encryptedId}], …} ]` | Filed financial reports (EPS, P/E, etc.) + report doc ids. |
| `/agm` | `symbol` *(req)* | `[ {companyNews{agmNotice{…}}, applicationDocumentDetailsList[…], …} ]` | Filed AGM notices + documents. |
| `/ReportFile` | `encryptedId` *(req)*, `download` (bool) | **PDF bytes** | A financial/AGM report PDF (inline by default; `download=true` to attach). |

<details>
<summary>Sample shapes</summary>

```jsonc
// GET /CompanyList  (one element)
{
  "id": 131, "companyName": "Nabil Bank Limited", "symbol": "NABIL",
  "securityName": "Nabil Bank Limited", "status": "A",
  "companyEmail": "company.affairs@nabilbank.com", "website": "www.nabilbank.com",
  "sectorName": "Commercial Banks", "regulatoryBody": "Nepal Rastra Bank",
  "instrumentType": "Equity"
}

// GET /SecurityList  (one element)
{
  "id": 9192, "symbol": "USHL", "securityName": "Upper Syange Hydropower Limited",
  "name": "(USHL) Upper Syange Hydropower Limited", "activeStatus": "A"
}

// GET /SectorScrips
{ "Commercial Banks": ["ADBL", "NABIL", ...], "Hydro Power": ["USHL", ...], ... }

// GET /CompanyIDKeyMap   (and /SecurityIDKeyMap)
{ "NABIL": 131, "NIMB": 132, "SCB": 133, ... }

// GET /CompanyProfile?symbol=NABIL
{
  "companyName": "Nabil Bank Limited", "companyEmail": "company.affairs@nabilbank.com",
  "companyProfile": "Established in 1984 AD, Nabil Bank has carved ...",
  "companyContactPerson": "Rajesh Bogati",
  "logoFilePath": "nabil_user/2025-11-09/Nabil Logo-Nepse_1762693286553.jpg",
  "addressType": "Registered Office", "addressField": "Durbar Marg",
  "phoneNumber": "014227181", "fax": "014226905", "town": "Kathmandu"
}

// GET /BoardOfDirectors?symbol=NABIL  (one element)
{
  "firstName": "...", "middleName": "...", "lastName": "...",
  "designation": "Chairman", "memberPhotoPath": "...jpg", "description": "..."
}

// GET /corporate-actions?symbol=NABIL  (one element)
{
  "activeStatus": "BONUS_APPROVED", "submittedDate": "2023-01-01T16:44:36.527",
  "fiscalYear": "2079-2080", "bonusPercentage": 18.5, "ratioNum": 185000,
  "ratioDen": 1000000, "cashDividend": null, "rightPercentage": null, "sdId": 539
}

// GET /financials?symbol=NABIL  (one element, trimmed)
{
  "id": 12345, "modifiedDate": "2025-...", 
  "fiscalReport": {
    "reportTypeMaster": { "reportName": "Annual Report" },
    "financialYear": { "fyName": "2080/81" },
    "peValue": 14.2, "epsValue": 38.5, "netWorthPerShare": 290.1, "profitAmount": ...
  },
  "applicationDocumentDetailsList": [
    { "documentType": 1, "filePath": "...pdf", "encryptedId": "<128-char id>" }
  ]
}
```

The `encryptedId` from `/financials` (or `/agm`) is what you pass to
`/ReportFile?encryptedId=...` to fetch the actual PDF.
</details>

### Company types / classification

| Endpoint | Query params | Response | Description |
|----------|--------------|----------|-------------|
| `/PromoterShares` | — | `{content:[ {symbol, securityName, companyId{…}, …} ], …}` | Promoter-share securities (paged envelope). |
| `/Classification` | — | `{content:[ {symbol, securityName, shareGroupId{…}, …} ], …}` | Securities with their share-group classification (paged envelope). |
| `/Debenture` | — | `[ {debentureName, debentureSymbol, couponRate, maturityDate, totalUnits, …} ]` | Listed debentures. |
| `/GovBonds` | — | `[ {bondName, couponRate, issueDate, maturityDate, amountInCrore, …} ]` | Government bonds. |

<details>
<summary>Sample shapes</summary>

```jsonc
// GET /Debenture  (one element)
{
  "id": 1, "debentureName": "...", "debentureSymbol": "NABILD2089",
  "couponRate": "8.5", "listingDate": "...", "totalUnits": 4000000.0,
  "maturityDate": "...", "searchName": "..."
}

// GET /GovBonds  (one element)
{
  "id": 1, "bondName": "...", "listingDate": "...", "maturityYear": 2030,
  "amountInCrore": 500, "couponRate": "6.0", "issueDate": "...",
  "maturityDate": "...", "searchName": "..."
}
```
</details>

### Per-scrip data

| Endpoint | Query params | Response | Description |
|----------|--------------|----------|-------------|
| `/DailyScripPriceGraph` | `symbol` *(req)* | `[ {contractQuantity, contractRate, time} ]` | Intraday price points for one scrip (`time` = Unix seconds). |
| `/CompanyPriceVolumeHistory` | `symbol` *(req)*, `start_date`, `end_date` (YYYY-MM-DD) | `[ {businessDate, totalTrades, totalTradedQuantity, totalTradedValue, highPrice, lowPrice, closePrice} ]` | Daily OHLC/volume history (defaults to last 365 days). |
| `/MarketDepth` | `symbol` *(req)* | `{totalBuyQty, totalSellQty, marketDepth{buyMarketDepthList[], sellMarketDepthList[]}}` | Live order-book depth. 404 when the market is closed. |

<details>
<summary>Sample shapes</summary>

```jsonc
// GET /CompanyPriceVolumeHistory?symbol=NABIL  (one element)
{
  "businessDate": "2026-06-12", "totalTrades": 412, "totalTradedQuantity": 31280,
  "totalTradedValue": 16700000.0, "highPrice": 537.0, "lowPrice": 531.0, "closePrice": 533.0
}

// GET /MarketDepth?symbol=NABIL
{
  "totalBuyQty": 17390, "totalSellQty": 18426,
  "marketDepth": {
    "buyMarketDepthList":  [ { "orderBookOrderPrice": 531.1, "quantity": 660, "orderCount": 3, "isBuy": 1, "buy": true, "sell": false } ],
    "sellMarketDepthList": [ { "orderBookOrderPrice": 532.0, "quantity": 318, "orderCount": 1, "isBuy": 2, "buy": false, "sell": true } ]
  }
}
```
</details>

### Price & floor sheets

| Endpoint | Query params | Response | Description |
|----------|--------------|----------|-------------|
| `/PriceVolumeHistory` | `business_date` (YYYY-MM-DD) | `{content:[ {symbol, openPrice, highPrice, lowPrice, totalTradedQuantity, …} ], …}` | "Today's price" table for a business date (default: latest). |
| `/FloorSheet` | — | `[ {contractId, stockSymbol, contractQuantity, contractRate, contractAmount, businessDate, …} ]` | **Entire** floor sheet for the current trading day. Large (tens of thousands of rows, ~20 MB). Served from the live collector once the day is complete; otherwise fetched page by page through the rate limiter (~2–3 s a page, so several minutes late in the day). |
| `/LiveFloorSheet` | `symbol`, `business_date`, `buyer`, `seller`, `after_contract`, `limit` (≤ 5000), `newest_first` | `{business_date, count, total_matching, rows:[ {contract_id, trade_time, symbol, buyer, seller, buyer_name, seller_name, quantity, rate, amount, …} ], next_after_contract}` | Trades captured by the **live collector**. NEPSE leaves buyer/seller broker empty while the market is open. Reads the local store, so it costs NEPSE nothing. For "only new trades", pass the previous `next_after_contract` as `after_contract`. |
| `/LiveFloorSheetStatus` | — | `{state, last_poll, trades_stored, backfill, complete, rate_limiter, …}` | Collector health: last poll, errors, backfill progress, request counters. |
| `/FloorSheetOf` | `symbol` *(req)*, `business_date` (YYYY-MM-DD) | `[ {contractId, stockSymbol, contractQuantity, contractRate, …} ]` | Floor sheet for one scrip. **Current trading day only** — other dates return `[]` (NEPSE removed the historical per-company floorsheet API). |

<details>
<summary>Sample shapes</summary>

```jsonc
// GET /FloorSheetOf?symbol=NABIL  (one element)
{
  "contractId": 2026061201023134, "stockSymbol": "NABIL", "stockId": 131,
  "buyerMemberId": "52", "sellerMemberId": "34", "contractQuantity": 10,
  "contractRate": 533.0, "contractAmount": 5330.0, "businessDate": "2026-06-12",
  "tradeBookId": 191877384, "tradeTime": "2026-06-12T14:59:47.853162",
  "buyerBrokerName": "Sundhara Securities Limited",
  "sellerBrokerName": "Vision Securities Pvt. Ltd", "securityName": "Nabil Bank Limited"
}

// GET /PriceVolumeHistory  -> Spring page envelope
{ "content": [ {...} ], "totalPages": 1, "totalElements": 342, "first": true, "last": true, ... }
```

> **Tip:** `/FloorSheet` returns ~20 MB of JSON and can freeze Swagger UI. Fetch
> it with `curl` or a script, not the `/docs` page.
</details>

#### Live floorsheet collector

Started with the server (`LIVE_FLOORSHEET=0` turns it off). From 10:45 (pre-open) to 15:40 Nepal time (after ~15:05 only the broker pass)
it follows NEPSE's floorsheet and stores every trade in `data/live_floorsheet.sqlite`:

- **One poll a minute** (randomised ±25 %). A poll reads only page 0, newest first, plus the
  next page only if page 0 was all new trades — normally **one request a minute**.
- Started mid-day, it **backfills** the earlier trades a few pages per poll, not all at once.
- It checks the market status every 10 minutes and polls only on days the market opened;
  after the close it does a final pass for the last trades.
- **Broker numbers after the close.** NEPSE hides buyer/seller brokers while the market is open
  and publishes them at the close. The collector then re-reads the day's sheet once (about 70
  pages, 10 per cycle, same rate limiter) and fills them into the stored trades, so the day is
  complete with brokers at about 15:05 (`brokers_done` / `trades_without_brokers` in
  `/LiveFloorSheetStatus`). It then stops until the next day; nothing is sent after 15:40.
- After an error the next poll waits 2×, 4×, 8× longer (up to 10 minutes).
- Restart-safe: it resumes from the newest stored contract.

#### Rate limiting (every request to nepalstock.com)

All requests — every endpoint, the collector and token refreshes — go through one
`RateLimiter` in `nepse_combined.py`:

| Rule | Default | Env var |
|------|---------|---------|
| Minimum gap between requests | 1.5 s + random 0–1.5 s | `NEPSE_MIN_GAP`, `NEPSE_JITTER` |
| Maximum per rolling minute | 25 | `NEPSE_MAX_PER_MINUTE` |
| Cooldown after 429 / 5xx / network error | 5 s, doubling, max 5 min | — |
| Retries per request | 3 (after the cooldown) | — |

Requests go one at a time (the full `/FloorSheet` no longer fires every page in parallel).
Collector settings: `LIVE_FS_POLL_SECONDS` (60), `LIVE_FS_BACKFILL_PAGES` (3),
`LIVE_FS_MAX_NEW_PAGES` (6), `LIVE_FS_DB`.

### Brokers / dealers

| Endpoint | Query params | Response | Description |
|----------|--------------|----------|-------------|
| `/BrokerList` | — | `{content:[ {memberCode, memberName, memberTMSLinkMapping{tmsLink}, …} ], …}` | Registered brokers (paged envelope). |
| `/StockDealerList` | — | `{content:[ {memberCode, memberName, isDealer, …} ], …}` | Registered stock dealers (paged envelope). |

### News & disclosures

These feeds are cleaned (HTML stripped), auto-classified into categories, and
**paginated server-side** (the upstream feed ignores paging and returns the
whole list, so results are cached for 5 minutes).

| Endpoint | Query params | Response | Description |
|----------|--------------|----------|-------------|
| `/NewsAlerts` | `page` (≥0), `size` (1–100), `category` | `{page, size, totalItems, totalPages, isFirst, isLast, content:[…]}` | NEPSE news & alerts. |
| `/CorporateDisclosure` | `page` (≥0), `size` (1–100), `category` | `{page, size, totalItems, totalPages, isFirst, isLast, content:[…]}` | Company corporate disclosures. |
| `/NewsCategories` | — | `{categories:[…]}` | The set of category labels used by the classifier. |

<details>
<summary>Sample shapes</summary>

```jsonc
// GET /NewsAlerts?page=0&size=20&category=DIVIDEND
{
  "page": 0, "size": 20, "totalItems": 137, "totalPages": 7,
  "isFirst": true, "isLast": false,
  "content": [
    {
      "id": 12345, "title": "...", "body": "...(HTML-stripped plain text)...",
      "category": "DIVIDEND", "publishedAt": "2026-06-...", "expiryDate": "...",
      "filePath": "...", "hasAttachment": true, "encryptedId": "..."
    }
  ]
}

// GET /CorporateDisclosure  (one content element)
{
  "id": 678, "symbol": "NABIL", "companyName": "Nabil Bank Limited",
  "title": "...", "body": "...", "category": "BOOK_CLOSE",
  "boardMeetingDate": null, "publishedAt": "2026-06-...",
  "filePath": "...", "hasAttachment": true
}
```

**Categories** (`/NewsCategories`): `PRICE_ADJUSTMENT`, `PROMOTER_CONVERSION`,
`IPO_LISTING`, `FPO_LISTING`, `RIGHT_SHARE`, `BONUS_LISTING`, `PREFERENCE_SHARE`,
`DEBENTURE`, `BOOK_CLOSE`, `BOOK_BUILDING`, `AGM`, `SGM`, `DIVIDEND`, `AUCTION`,
`MERGER_ACQUISITION`, `SUSPENSION`, `RESUMPTION`, `ANNUAL_FEE`, `QII`, `GENERAL`.
</details>

### Browser UIs (HTML pages)

These return interactive HTML pages, not JSON — open them in a browser.

| Endpoint | Description |
|----------|-------------|
| `/financials-view` | Pick a company → see its filed reports → view the PDFs inline. Chains `/CompanyList` → `/financials` → `/ReportFile` for you (no need to copy `encryptedId`s by hand). |
| `/whorthey` | Drill-down browser: companies → board members → member details + photo, with heuristic "possible connections" detected from member bios. |

---

## Usage examples

### cURL

```bash
# Is the market open?
curl http://localhost:7000/MarketStatus

# Company fundamentals
curl "http://localhost:7000/CompanyDetails?symbol=NABIL"

# 6 months of daily history
curl "http://localhost:7000/CompanyPriceVolumeHistory?symbol=NABIL&start_date=2026-01-01&end_date=2026-06-15"

# Dividend-related news, page 1
curl "http://localhost:7000/NewsAlerts?page=0&size=20&category=DIVIDEND"

# Save a company logo
curl "http://localhost:7000/CompanyLogo?symbol=NABIL" -o nabil.jpg
```

### Python

```python
import httpx

base = "http://localhost:7000"

# Market status
print(httpx.get(f"{base}/MarketStatus").json())

# All companies in the Commercial Banks sector
sectors = httpx.get(f"{base}/SectorScrips").json()
print(sectors["Commercial Banks"])

# Today's top gainers
for g in httpx.get(f"{base}/TopGainers").json()[:5]:
    print(g["symbol"], g["percentageChange"], "%")

# Download a financial report PDF
fins = httpx.get(f"{base}/financials", params={"symbol": "NABIL"}).json()
eid = fins[0]["applicationDocumentDetailsList"][0]["encryptedId"]
pdf = httpx.get(f"{base}/ReportFile", params={"encryptedId": eid})
open("nabil_report.pdf", "wb").write(pdf.content)
```

### JavaScript (browser / Node)

```js
const base = "http://localhost:7000";

const status = await (await fetch(`${base}/MarketStatus`)).json();
console.log(status.isOpen);

const gainers = await (await fetch(`${base}/TopGainers`)).json();
console.table(gainers.slice(0, 5));
```

---

## Using the library directly (no HTTP)

`nepse_combined.py` exposes both an async and a sync client:

```python
import asyncio
from nepse_combined import AsyncNepse, Nepse

# Async
async def main():
    nepse = AsyncNepse()
    nepse.setTLSVerification(False)
    print(await nepse.getMarketStatus())
    print(await nepse.getCompanyDetails("NABIL"))
    await nepse.client.aclose()

asyncio.run(main())

# Sync
nepse = Nepse()
nepse.setTLSVerification(False)
print(nepse.getMarketStatus())
print(nepse.getTopGainers())
```

---

## Disclaimer

This is an **unofficial** wrapper and is not affiliated with or endorsed by the
Nepal Stock Exchange. It depends on `nepalstock.com`'s private endpoints, which
can change without notice. Use for personal/educational purposes and respect
NEPSE's terms of service.
