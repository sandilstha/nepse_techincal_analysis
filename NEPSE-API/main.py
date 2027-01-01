"""
main.py
=======
FastAPI server that exposes every public method of the (combined) NEPSE library
as an HTTP endpoint.

Run with:
    uvicorn main:app --reload --host 0.0.0.0 --port 8000

Interactive docs are then available at:
    http://localhost:8000/docs        (Swagger UI)
    http://localhost:8000/redoc       (ReDoc)

NOTE on TLS:
    nepalstock.com occasionally serves a certificate chain that the local trust
    store rejects. If you get SSL errors, start the server with the env var
    NEPSE_TLS_VERIFY=false  to disable certificate verification.
"""

import os
import time
from contextlib import asynccontextmanager

import mimetypes

from fastapi import FastAPI, HTTPException, Query
from fastapi.responses import HTMLResponse, JSONResponse, Response

from nepse_combined import (
    AsyncNepse,
    NepseInvalidClientRequest,
    NepseInvalidServerResponse,
    NepseNetworkError,
    NepseRateLimited,
    NepseTokenExpired,
)
from live_floorsheet import LiveFloorsheetCollector
from news_utils import (
    clean_disclosure,
    clean_news_alert,
    list_categories,
    paginate,
)

# Single shared client for the whole app. Every request it sends is paced by
# its RateLimiter (see nepse_combined.RateLimiter).
nepse = AsyncNepse()

# Background live-floorsheet collector (set LIVE_FLOORSHEET=0 to disable).
live = LiveFloorsheetCollector(nepse) if os.environ.get("LIVE_FLOORSHEET", "1") != "0" else None

# TLS verification.
# nepalstock.com serves a cert chain the local trust store rejects, and the
# library retries ConnectError *forever* -> a hung request. So we default
# verification OFF for this host. Set NEPSE_TLS_VERIFY=true to force it on.
if os.environ.get("NEPSE_TLS_VERIFY", "false").lower() not in ("true", "1", "yes"):
    nepse.setTLSVerification(False)


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Warm up the token manager so the first real request isn't slow / racy.
    try:
        await nepse.getMarketStatus()
    except Exception:
        # Don't block startup if NEPSE is unreachable; endpoints will surface
        # the error per-request instead.
        pass
    if live:
        live.start()
    yield
    if live:
        await live.stop()
    # Clean shutdown of the underlying httpx.AsyncClient.
    await nepse.client.aclose()


app = FastAPI(
    title="NEPSE API",
    description="Unofficial REST wrapper around the Nepal Stock Exchange (nepalstock.com) data feeds.",
    version="1.0.0",
    lifespan=lifespan,
)


# --------------------------------------------------------------------------- #
# Case-insensitive paths: /floorsheet, /FLOORSHEET, ... all resolve to
# /FloorSheet. Every route here is a static path, so a lowercase lookup table
# is enough. Built lazily because routes are still being registered at import.
# --------------------------------------------------------------------------- #
_canonical_paths: dict[str, str] = {}


@app.middleware("http")
async def case_insensitive_paths(request, call_next):
    if not _canonical_paths:
        _canonical_paths.update(
            {route.path.lower(): route.path for route in app.routes}
        )
    path = request.scope["path"]
    if path not in _canonical_paths.values():
        canonical = _canonical_paths.get(path.lower())
        if canonical:
            request.scope["path"] = canonical
    return await call_next(request)


# --------------------------------------------------------------------------- #
# Helper: turn the library's exceptions into clean HTTP errors.
# --------------------------------------------------------------------------- #
async def _call(coro):
    try:
        return await coro
    except NepseInvalidClientRequest:
        raise HTTPException(status_code=400, detail="NEPSE rejected the request (400).")
    except NepseTokenExpired:
        raise HTTPException(status_code=401, detail="NEPSE access token expired (401).")
    except NepseRateLimited:
        raise HTTPException(status_code=429, detail="NEPSE is rate-limiting; try again in a few minutes.")
    except NepseInvalidServerResponse:
        raise HTTPException(status_code=502, detail="NEPSE returned an invalid response (502).")
    except NepseNetworkError:
        raise HTTPException(status_code=503, detail="NEPSE network error.")
    except KeyError as exc:
        # Unknown symbol when looking up the symbol -> id keymap.
        raise HTTPException(status_code=404, detail=f"Unknown symbol: {exc}.")
    except Exception as exc:  # pragma: no cover - last-resort guard
        raise HTTPException(status_code=500, detail=f"Unexpected error: {exc}")


# --------------------------------------------------------------------------- #
# Tiny TTL cache.
# The news feeds ignore pagination and return the *entire* list (thousands of
# rows, multiple MB) on every call. We page client-side, so without a cache
# every page request would re-download the whole feed. Cache the raw list for
# a short window instead.
# --------------------------------------------------------------------------- #
_CACHE_TTL = 300  # seconds
_cache: dict[str, tuple[float, object]] = {}


async def _cached(key, coro_factory):
    now = time.monotonic()
    entry = _cache.get(key)
    if entry is not None and now - entry[0] < _CACHE_TTL:
        return entry[1]
    data = await _call(coro_factory())
    _cache[key] = (now, data)
    return data


# =============================================================================
# Meta
# =============================================================================
@app.get("/", tags=["meta"])
async def root():
    """List all available endpoints."""
    return {
        "name": "NEPSE API",
        "docs": "/docs",
        "endpoints": sorted(
            route.path for route in app.routes if getattr(route, "methods", None)
        ),
    }


# =============================================================================
# Market status / summary  (GET)
# =============================================================================
@app.get("/MarketStatus", tags=["market"])
async def market_status():
    return await _call(nepse.getMarketStatus())


@app.get("/IsNepseOpen", tags=["market"])
async def is_nepse_open():
    return await _call(nepse.isNepseOpen())


@app.get("/Holidays", tags=["market"])
async def holidays(year: int = Query(..., ge=2000, le=2100, description="AD year, e.g. 2026")):
    """Days NEPSE lists as closed in one AD year."""
    return await _call(nepse.requestGETAPI(url=f"/api/nots/holiday/list?year={year}"))


@app.get("/Summary", tags=["market"])
async def summary():
    return await _call(nepse.getSummary())


@app.get("/PriceVolume", tags=["market"])
async def price_volume():
    return await _call(nepse.getPriceVolume())


@app.get("/SupplyDemand", tags=["market"])
async def supply_demand():
    return await _call(nepse.getSupplyDemand())


@app.get("/LiveMarket", tags=["market"])
async def live_market():
    return await _call(nepse.getLiveMarket())


# =============================================================================
# Top ten / gainers / losers  (GET)
# =============================================================================
@app.get("/TopTenTradeScrips", tags=["top-ten"])
async def top_ten_trade():
    return await _call(nepse.getTopTenTradeScrips())


@app.get("/TopTenTransactionScrips", tags=["top-ten"])
async def top_ten_transaction():
    return await _call(nepse.getTopTenTransactionScrips())


@app.get("/TopTenTurnoverScrips", tags=["top-ten"])
async def top_ten_turnover():
    return await _call(nepse.getTopTenTurnoverScrips())


@app.get("/TopGainers", tags=["top-ten"])
async def top_gainers():
    return await _call(nepse.getTopGainers())


@app.get("/TopLosers", tags=["top-ten"])
async def top_losers():
    return await _call(nepse.getTopLosers())


# =============================================================================
# Indices  (GET)
# =============================================================================
@app.get("/NepseIndex", tags=["index"])
async def nepse_index():
    return await _call(nepse.getNepseIndex())


@app.get("/NepseSubIndices", tags=["index"])
async def nepse_subindices():
    return await _call(nepse.getNepseSubIndices())


# =============================================================================
# Daily index graphs  (POST under the hood, exposed as GET)
# =============================================================================
@app.get("/DailyNepseIndexGraph", tags=["graph"])
async def daily_nepse_index_graph():
    return await _call(nepse.getDailyNepseIndexGraph())


@app.get("/DailySensitiveIndexGraph", tags=["graph"])
async def daily_sensitive_index_graph():
    return await _call(nepse.getDailySensitiveIndexGraph())


@app.get("/DailyFloatIndexGraph", tags=["graph"])
async def daily_float_index_graph():
    return await _call(nepse.getDailyFloatIndexGraph())


@app.get("/DailySensitiveFloatIndexGraph", tags=["graph"])
async def daily_sensitive_float_index_graph():
    return await _call(nepse.getDailySensitiveFloatIndexGraph())


@app.get("/DailyBankSubindexGraph", tags=["graph"])
async def daily_bank_subindex_graph():
    return await _call(nepse.getDailyBankSubindexGraph())


@app.get("/DailyDevelopmentBankSubindexGraph", tags=["graph"])
async def daily_development_bank_subindex_graph():
    return await _call(nepse.getDailyDevelopmentBankSubindexGraph())


@app.get("/DailyFinanceSubindexGraph", tags=["graph"])
async def daily_finance_subindex_graph():
    return await _call(nepse.getDailyFinanceSubindexGraph())


@app.get("/DailyHotelTourismSubindexGraph", tags=["graph"])
async def daily_hotel_tourism_subindex_graph():
    return await _call(nepse.getDailyHotelTourismSubindexGraph())


@app.get("/DailyHydroSubindexGraph", tags=["graph"])
async def daily_hydro_subindex_graph():
    return await _call(nepse.getDailyHydroSubindexGraph())


@app.get("/DailyInvestmentSubindexGraph", tags=["graph"])
async def daily_investment_subindex_graph():
    return await _call(nepse.getDailyInvestmentSubindexGraph())


@app.get("/DailyLifeInsuranceSubindexGraph", tags=["graph"])
async def daily_life_insurance_subindex_graph():
    return await _call(nepse.getDailyLifeInsuranceSubindexGraph())


@app.get("/DailyManufacturingSubindexGraph", tags=["graph"])
async def daily_manufacturing_subindex_graph():
    return await _call(nepse.getDailyManufacturingSubindexGraph())


@app.get("/DailyMicrofinanceSubindexGraph", tags=["graph"])
async def daily_microfinance_subindex_graph():
    return await _call(nepse.getDailyMicrofinanceSubindexGraph())


@app.get("/DailyMutualfundSubindexGraph", tags=["graph"])
async def daily_mutualfund_subindex_graph():
    return await _call(nepse.getDailyMutualfundSubindexGraph())


@app.get("/DailyNonLifeInsuranceSubindexGraph", tags=["graph"])
async def daily_non_life_insurance_subindex_graph():
    return await _call(nepse.getDailyNonLifeInsuranceSubindexGraph())


@app.get("/DailyOthersSubindexGraph", tags=["graph"])
async def daily_others_subindex_graph():
    return await _call(nepse.getDailyOthersSubindexGraph())


@app.get("/DailyTradingSubindexGraph", tags=["graph"])
async def daily_trading_subindex_graph():
    return await _call(nepse.getDailyTradingSubindexGraph())


# =============================================================================
# Companies / securities  (GET)
# =============================================================================
@app.get("/CompanyList", tags=["company"])
async def company_list():
    return await _call(nepse.getCompanyList())


@app.get("/SecurityList", tags=["company"])
async def security_list():
    return await _call(nepse.getSecurityList())


@app.get("/SectorScrips", tags=["company"])
async def sector_scrips():
    return await _call(nepse.getSectorScrips())


@app.get("/CompanyIDKeyMap", tags=["company"])
async def company_id_keymap(force_update: bool = Query(False)):
    return await _call(nepse.getCompanyIDKeyMap(force_update=force_update))


@app.get("/SecurityIDKeyMap", tags=["company"])
async def security_id_keymap(force_update: bool = Query(False)):
    return await _call(nepse.getSecurityIDKeyMap(force_update=force_update))


@app.get("/CompanyDetails", tags=["company"])
async def company_details(symbol: str = Query(..., description="Scrip symbol, e.g. NABIL")):
    return await _call(nepse.getCompanyDetails(symbol))


@app.get("/CompanyProfile", tags=["company"])
async def company_profile(symbol: str = Query(..., description="Scrip symbol, e.g. NABIL")):
    return await _call(nepse.getCompanyProfiles(symbol))



@app.get(
    "/CompanyLogo",
    tags=["company"],
    responses={200: {"content": {"image/*": {}}}, 404: {"description": "No logo on file"}},
)
async def company_logo(symbol: str = Query(..., description="Scrip symbol, e.g. NABIL")):
    """Return the company's logo as a raw image (usable directly in <img src>)."""
    image_bytes, file_location = await _call(nepse.getCompanyLogo(symbol))
    if not image_bytes:
        raise HTTPException(status_code=404, detail=f"No logo on file for {symbol.upper()}.")
    media_type = mimetypes.guess_type(file_location)[0] or "image/jpeg"
    # Logos rarely change; let clients/CDNs cache for a day.
    return Response(
        content=image_bytes,
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )

@app.get("/BoardOfDirectors", tags=["company"])
async def board_of_directors(symbol: str = Query(..., description="Scrip symbol, e.g. NABIL")):
    return await _call(nepse.getBoardOfDirectors(symbol))


@app.get(
    "/BoardOfDirectorsImage",
    tags=["company"],
    responses={200: {"content": {"image/*": {}}}, 404: {"description": "No photo on file"}},
)
async def board_of_directors_image(
    symbol: str = Query(..., description="Scrip symbol, e.g. NABIL"),
    index: int = Query(0, ge=0, description="Position of the director in the board list"),
):
    """Return a board-of-directors member's photo as a raw image (usable in <img src>)."""
    directors = await _call(nepse.getBoardOfDirectors(symbol))
    if not directors or index >= len(directors):
        raise HTTPException(
            status_code=404,
            detail=f"No director at index {index} for {symbol.upper()}.",
        )
    photo_path = directors[index].get("memberPhotoPath")
    image_bytes, file_location = await _call(nepse.getBoardOfDirectorsImage(photo_path))
    if not image_bytes:
        raise HTTPException(
            status_code=404,
            detail=f"No photo on file for director at index {index} of {symbol.upper()}.",
        )
    media_type = mimetypes.guess_type(file_location)[0] or "image/jpeg"
    # Director photos rarely change; let clients/CDNs cache for a day.
    return Response(
        content=image_bytes,
        media_type=media_type,
        headers={"Cache-Control": "public, max-age=86400"},
    )

@app.get("/corporate-actions", tags = ["company"])
async def corporate_actions(symbol: str = Query(..., description="Script symbol, e.g. NABIL")):
    return await _call(nepse.getCorporateActions(symbol))

@app.get("/financials", tags = ["company"])
async def financials(symbol: str = Query(..., description="Scrip symbol, e.g. NABIL")):
    return await _call(nepse.getFinancials(symbol))

@app.get("/agm",tags = ["company"])
async def agm(symbol: str = Query(..., description="Scrip symbol, e.g. NABIL")):
    return await _call(nepse.getAgm(symbol))

@app.get(
    "/ReportFile",
    tags=["company"],
    responses={200: {"content": {"application/pdf": {}}}, 404: {"description": "No file"}},
)
async def report_file(
    encrypted_id: str = Query(
        ...,
        alias="encryptedId",
        description="Full encryptedId from /financials "
        "(applicationDocumentDetailsList[].encryptedId)",
    ),
    download: bool = Query(False, description="Force download instead of inline view"),
):
    """View a financial report PDF inline (usable directly in <embed>/<iframe>)."""
    content, media_type = await _call(nepse.getReportFile(encrypted_id))
    if not content:
        raise HTTPException(status_code=404, detail="No report file for that encryptedId.")
    disposition = "attachment" if download else "inline"
    return Response(
        content=content,
        media_type=media_type or "application/pdf",
        headers={
            "Content-Disposition": f'{disposition}; filename="report.pdf"',
            "Cache-Control": "public, max-age=86400",
        },
    )


# --------------------------------------------------------------------------- #
# Financial-reports browser: pick a company -> see its filed reports -> view the
# PDF inline. Removes the need to copy 128-char encryptedIds by hand: the page
# walks /CompanyList -> /financials -> /ReportFile for you.
# --------------------------------------------------------------------------- #
_FINANCIALS_PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>NEPSE financial reports</title>
<style>
  :root { --bd:#e2e2e2; --mut:#666; --acc:#1a56db; --bg:#fafafa; }
  * { box-sizing: border-box; }
  html, body { height: 100%; margin: 0; }
  body { font-family: system-ui, sans-serif; color:#222; background:var(--bg);
         display:flex; flex-direction:column; }
  header { padding: 12px 18px; border-bottom:1px solid var(--bd); background:#fff; }
  header h1 { margin:0; font-size:17px; }
  .wrap { flex:1; display:flex; min-height:0; }
  .pane { display:flex; flex-direction:column; min-height:0; }
  .left { width: 380px; border-right:1px solid var(--bd); }
  .right { flex:1; background:#525659; }
  .scroll { overflow:auto; padding:12px; }
  .search { width:100%; padding:8px 10px; border:1px solid var(--bd); border-radius:6px;
            font-size:14px; }
  .crumbs { font-size:13px; color:var(--mut); margin:10px 2px; }
  .crumbs a { color:var(--acc); cursor:pointer; }
  ul.list { list-style:none; margin:0; padding:0; }
  ul.list li { padding:10px 11px; border:1px solid var(--bd); border-radius:8px;
               margin-bottom:7px; cursor:pointer; background:#fff; }
  ul.list li:hover { border-color:var(--acc); }
  .sym { font-weight:600; } .sub { color:var(--mut); font-size:12px; }
  .rep { border:1px solid var(--bd); border-radius:9px; padding:11px; margin-bottom:9px;
         background:#fff; }
  .rep h3 { margin:0 0 4px; font-size:14px; }
  .rep .meta { color:var(--mut); font-size:12px; margin-bottom:8px; }
  .rep .stats { font-size:12px; color:#333; margin-bottom:8px; }
  .rep .stats span { display:inline-block; margin-right:10px; }
  .btns { display:flex; gap:6px; flex-wrap:wrap; }
  .btn { font-size:12px; border:1px solid var(--bd); border-radius:6px; padding:5px 10px;
         cursor:pointer; background:#fff; color:#222; text-decoration:none; }
  .btn:hover { border-color:var(--acc); color:var(--acc); }
  .btn.primary { background:var(--acc); color:#fff; border-color:var(--acc); }
  .btn.primary:hover { color:#fff; opacity:.92; }
  iframe { border:0; width:100%; height:100%; }
  .empty { color:#ddd; display:flex; align-items:center; justify-content:center; height:100%;
           font-size:14px; text-align:center; padding:20px; }
  .muted { color:var(--mut); } .err { color:#b91c1c; }
</style>
</head>
<body>
<header><h1>NEPSE financial reports</h1></header>
<div class="wrap">
  <div class="pane left scroll" id="left"><p class="muted">Loading companies&hellip;</p></div>
  <div class="pane right" id="right"><div class="empty">Select a report to view its PDF here.</div></div>
</div>
<script>
const left = document.getElementById('left');
const right = document.getElementById('right');
let COMPANIES = [];

function pick(o,ks){ for(const k of ks) if(o&&o[k]) return o[k]; return ''; }
function esc(s){ return String(s ?? '').replace(/[&<>"]/g,c=>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }
async function getJSON(u){ const r=await fetch(u); if(!r.ok) throw new Error('HTTP '+r.status); return r.json(); }

async function ensureCompanies(){
  if(COMPANIES.length===0) COMPANIES = await getJSON('CompanyList');
  return COMPANIES;
}

// ---- Company picker ----
async function showCompanies(){
  left.innerHTML = '<p class="muted">Loading companies&hellip;</p>';
  try { await ensureCompanies(); }
  catch(e){ left.innerHTML = `<p class="err">Failed to load companies: ${esc(e.message)}</p>`; return; }
  left.innerHTML = `<input class="search" placeholder="Search company by symbol or name&hellip;">
                    <div class="crumbs">Companies</div><ul class="list"></ul>`;
  const ul = left.querySelector('ul');
  const render = items => {
    ul.innerHTML = items.slice(0,400).map(c =>
      `<li data-sym="${esc(pick(c,['symbol']))}"><span class="sym">${esc(pick(c,['symbol']))}</span>
       <span class="sub">&nbsp; ${esc(pick(c,['companyName','securityName']))}</span></li>`).join('')
      || '<p class="muted">No matches.</p>';
    ul.querySelectorAll('li[data-sym]').forEach(li => li.onclick = () => showReports(li.dataset.sym));
  };
  render(COMPANIES);
  const box = left.querySelector('.search');
  box.oninput = () => { const q=box.value.trim().toLowerCase();
    render(!q?COMPANIES:COMPANIES.filter(c =>
      (pick(c,['symbol'])+' '+pick(c,['companyName','securityName'])).toLowerCase().includes(q))); };
}

// ---- Reports for one company ----
async function showReports(symbol){
  left.innerHTML = `<div class="crumbs"><a id="back">&lsaquo; Companies</a> &rsaquo; ${esc(symbol)}</div>
                    <p class="muted">Loading reports&hellip;</p>`;
  left.querySelector('#back').onclick = showCompanies;
  let reports;
  try { reports = await getJSON('financials?symbol='+encodeURIComponent(symbol)); }
  catch(e){ left.querySelector('.muted').outerHTML = `<p class="err">Failed: ${esc(e.message)}</p>`; return; }
  if(!Array.isArray(reports) || reports.length===0){
    left.querySelector('.muted').outerHTML = '<p class="muted">No financial reports on file.</p>'; return; }

  // Newest first by modifiedDate.
  reports.sort((a,b)=> String(b.modifiedDate||'').localeCompare(String(a.modifiedDate||'')));
  const html = reports.map(r => {
    const fr = r.fiscalReport || {};
    const type = fr.reportTypeMaster && fr.reportTypeMaster.reportName || 'Report';
    const qtr  = fr.quarterMaster && fr.quarterMaster.quarterName || '';
    const fy   = fr.financialYear && fr.financialYear.fyName || '';
    const stats = [];
    if(fr.epsValue!=null) stats.push(`<span>EPS <b>${esc(fr.epsValue)}</b></span>`);
    if(fr.peValue!=null) stats.push(`<span>P/E <b>${esc(fr.peValue)}</b></span>`);
    if(fr.netWorthPerShare!=null) stats.push(`<span>Net worth/share <b>${esc(fr.netWorthPerShare)}</b></span>`);
    const docs = (r.applicationDocumentDetailsList||[]).filter(d => d.encryptedId);
    const btns = docs.length ? docs.map((d,i) => {
      const u = 'ReportFile?encryptedId='+encodeURIComponent(d.encryptedId);
      const label = docs.length>1 ? `View PDF ${i+1}` : 'View PDF';
      return `<button class="btn primary" data-eid="${esc(d.encryptedId)}">${label}</button>
              <a class="btn" href="${u}" target="_blank" rel="noopener">Open tab</a>
              <a class="btn" href="${u}&download=true">Download</a>`;
    }).join('') : '<span class="muted" style="font-size:12px">No document attached.</span>';
    const sub = [qtr, fy && ('FY '+fy), r.modifiedDate && r.modifiedDate.slice(0,10)].filter(Boolean).join(' &middot; ');
    return `<div class="rep"><h3>${esc(type)}</h3>
              <div class="meta">${sub}</div>
              ${stats.length?`<div class="stats">${stats.join('')}</div>`:''}
              <div class="btns">${btns}</div></div>`;
  }).join('');
  left.innerHTML = `<div class="crumbs"><a id="back2">&lsaquo; Companies</a> &rsaquo; ${esc(symbol)}</div>${html}`;
  left.querySelector('#back2').onclick = showCompanies;
  left.querySelectorAll('button[data-eid]').forEach(b =>
    b.onclick = () => viewPdf(b.dataset.eid));
}

// ---- Inline PDF viewer ----
function viewPdf(encryptedId){
  const u = 'ReportFile?encryptedId='+encodeURIComponent(encryptedId);
  right.innerHTML = `<iframe src="${u}" title="report"></iframe>`;
}

showCompanies();
</script>
</body>
</html>"""


@app.get("/financials-view", response_class=HTMLResponse, tags=["company"])
async def financials_view():
    """User-friendly browser: pick a company, see its reports, view PDFs inline.

    No need to copy encryptedIds — the page chains /CompanyList -> /financials ->
    /ReportFile for you.
    """
    return HTMLResponse(_FINANCIALS_PAGE)


# --------------------------------------------------------------------------- #
# whorthey: a drill-down browser UI.
#
# Rather than fetching every company's board up front (hundreds of upstream
# calls), this serves a single page that lazily walks the existing JSON
# endpoints on demand:
#     company list  ->  click a company  ->  its board members
#                   ->  click a member   ->  that member's details + photo
# Photos come straight from /BoardOfDirectorsImage; details from
# /BoardOfDirectors. No new data endpoints needed.
# --------------------------------------------------------------------------- #
# NOTE: raw string (r\"\"\") so the embedded JS regex backslashes (\\b, \\d, the
# char-class escapes in connectionsFromBio) survive verbatim. A plain triple-
# quoted string mangles them (\\b -> backspace, \\\\ -> \\) and breaks the script.
_WHORTHEY_PAGE = r"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>whorthey - NEPSE companies & board members</title>
<style>
  :root { --bd:#e2e2e2; --mut:#666; --acc:#1a56db; --bg:#fafafa; }
  * { box-sizing: border-box; }
  body { font-family: system-ui, sans-serif; margin: 0; color:#222; background:var(--bg); }
  header { padding: 16px 20px; border-bottom: 1px solid var(--bd); background:#fff; }
  header h1 { margin: 0; font-size: 18px; }
  nav.crumbs { padding: 10px 20px; font-size: 14px; color: var(--mut); }
  nav.crumbs a { color: var(--acc); cursor: pointer; text-decoration: none; }
  nav.crumbs a:hover { text-decoration: underline; }
  main { padding: 8px 20px 40px; }
  .search { width: 100%; max-width: 420px; padding: 8px 10px; margin: 8px 0 16px;
            border: 1px solid var(--bd); border-radius: 6px; font-size: 14px; }
  ul.list { list-style: none; margin: 0; padding: 0; }
  ul.list li { padding: 11px 12px; border: 1px solid var(--bd); border-radius: 8px;
               margin-bottom: 8px; cursor: pointer; background:#fff; display:flex;
               justify-content: space-between; align-items: center; gap: 10px; }
  ul.list li:hover { border-color: var(--acc); }
  .sym { font-weight: 600; }
  .sub { color: var(--mut); font-size: 13px; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(180px,1fr));
          gap: 14px; }
  .card { border: 1px solid var(--bd); border-radius: 10px; padding: 14px; text-align:center;
          cursor: pointer; background:#fff; }
  .card:hover { border-color: var(--acc); }
  .avatar { width: 96px; height: 96px; border-radius: 50%; object-fit: cover;
            background:#eee; margin: 0 auto 10px; display:block; }
  .detail { display: flex; gap: 24px; flex-wrap: wrap; align-items: flex-start; }
  .detail img { width: 200px; height: 240px; object-fit: cover; border:1px solid var(--bd);
                border-radius: 10px; background:#eee; }
  table.kv { border-collapse: collapse; font-size: 14px; }
  table.kv td { padding: 6px 12px; border-bottom: 1px solid var(--bd); vertical-align: top; }
  table.kv td.k { color: var(--mut); white-space: nowrap; }
  .conn { margin-top: 18px; }
  .conn h3 { margin: 0 0 8px; font-size: 14px; }
  .chips { display: flex; flex-wrap: wrap; gap: 8px; }
  .chip { border: 1px solid var(--bd); border-radius: 999px; padding: 5px 12px; cursor: pointer;
          background: #fff; font-size: 13px; }
  .chip:hover { border-color: var(--acc); color: var(--acc); }
  .chip .csym { font-weight: 600; }
  .muted { color: var(--mut); }
  .err { color: #b91c1c; }
</style>
</head>
<body>
<header><h1>whorthey</h1></header>
<nav class="crumbs" id="crumbs"></nav>
<main id="view"><p class="muted">Loading companies&hellip;</p></main>
<script>
const view = document.getElementById('view');
const crumbs = document.getElementById('crumbs');
let COMPANIES = [];

// Pick the most human-friendly value from a record, trying likely field names.
function pick(obj, keys) {
  for (const k of keys) if (obj && obj[k]) return obj[k];
  return '';
}
// Build a member's display name from whatever name parts they actually have.
function memberName(m, i) {
  const name = [m.firstName, m.middleName, m.lastName]
    .map(s => (s || '').trim()).filter(Boolean).join(' ');
  return name || pick(m,['memberName','fullName','name','directorName']) || ('Member ' + (i + 1));
}
function esc(s){ return String(s ?? '').replace(/[&<>"]/g, c =>
  ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;'}[c])); }

async function getJSON(url){
  const r = await fetch(url);
  if(!r.ok) throw new Error('HTTP '+r.status+' for '+url);
  return r.json();
}

function setCrumbs(parts){
  crumbs.innerHTML = parts.map((p,i)=>
    p.onclick ? `<a data-i="${i}">${esc(p.label)}</a>` : `<span>${esc(p.label)}</span>`
  ).join(' &rsaquo; ');
  parts.forEach((p,i)=>{
    if(p.onclick){ crumbs.querySelector(`[data-i="${i}"]`).onclick = p.onclick; }
  });
}

// Load the company list once; reused both for the list view and for detecting
// company mentions inside a member's bio.
async function ensureCompanies(){
  if(COMPANIES.length === 0){
    COMPANIES = await getJSON('CompanyList');
  }
  return COMPANIES;
}

// ---- Level 1: company list ----
async function showCompanies(){
  setCrumbs([{label:'Companies'}]);
  view.innerHTML = '<p class="muted">Loading companies&hellip;</p>';
  try { await ensureCompanies(); }
  catch(e){ view.innerHTML = `<p class="err">Failed to load companies: ${esc(e.message)}</p>`; return; }
  const render = (items) => {
    view.querySelector('ul').innerHTML = items.map(c => {
      const sym = pick(c,['symbol']);
      const name = pick(c,['companyName','securityName','companyShortName']);
      return `<li data-sym="${esc(sym)}"><span class="sym">${esc(sym)}</span>
              <span class="sub">${esc(name)}</span></li>`;
    }).join('') || '<p class="muted">No matches.</p>';
    view.querySelectorAll('li[data-sym]').forEach(li =>
      li.onclick = () => showBoard(li.dataset.sym));
  };
  view.innerHTML = `<input class="search" placeholder="Filter by symbol or name&hellip;">
                    <ul class="list"></ul>`;
  render(COMPANIES);
  const box = view.querySelector('.search');
  box.oninput = () => {
    const q = box.value.trim().toLowerCase();
    render(!q ? COMPANIES : COMPANIES.filter(c =>
      (pick(c,['symbol'])+' '+pick(c,['companyName','securityName'])).toLowerCase().includes(q)));
  };
}

// ---- Level 2: board members of one company ----
async function showBoard(symbol){
  setCrumbs([{label:'Companies', onclick: showCompanies}, {label: symbol}]);
  view.innerHTML = '<p class="muted">Loading board members&hellip;</p>';
  ensureCompanies().catch(()=>{});  // warm the list for bio connection detection
  let members;
  try { members = await getJSON('BoardOfDirectors?symbol='+encodeURIComponent(symbol)); }
  catch(e){ view.innerHTML = `<p class="err">Failed to load board: ${esc(e.message)}</p>`; return; }
  if(!Array.isArray(members) || members.length === 0){
    view.innerHTML = '<p class="muted">No board members on file for '+esc(symbol)+'.</p>'; return;
  }
  view.innerHTML = '<div class="grid">' + members.map((m,i) => {
    const name = memberName(m, i);
    const desg = pick(m,['designation','position','post','title']);
    const photo = m.memberPhotoPath
      ? `BoardOfDirectorsImage?symbol=${encodeURIComponent(symbol)}&index=${i}` : '';
    const img = photo
      ? `<img class="avatar" src="${photo}" alt="" onerror="this.style.visibility='hidden'">`
      : `<div class="avatar"></div>`;
    return `<div class="card" data-i="${i}">${img}
            <div class="sym">${esc(name)}</div>
            <div class="sub">${esc(desg)}</div></div>`;
  }).join('') + '</div>';
  view.querySelectorAll('.card[data-i]').forEach(card =>
    card.onclick = () => showMember(symbol, members, parseInt(card.dataset.i,10)));
}

// Reduce a company name to a distinctive core for matching inside free text:
// drop punctuation and generic legal suffixes, keep the identifying words.
function coreName(name){
  return String(name||'').toLowerCase()
    .replace(/[^a-z0-9 ]+/g,' ')
    .replace(/\b(limited|ltd|company|co|public|pvt|private|corporation|corp)\b/g,' ')
    .replace(/\s+/g,' ').trim();
}

// Prefer the "main" listing when several symbols share one issuer name:
// fewer digits (equity over debentures/funds), then the shorter symbol.
function preferSym(a, b){
  const da = (a.match(/\d/g)||[]).length, db = (b.match(/\d/g)||[]).length;
  if(da !== db) return da < db;
  return a.length < b.length;
}

// Scan a member's bio text for mentions of OTHER listed companies, so we can
// surface likely cross-company connections. Heuristic + substring based, so it
// is labelled "possible" in the UI. Returns one company record per issuer.
function connectionsFromBio(description, currentSymbol){
  const desc = String(description||'').toLowerCase();
  if(!desc) return [];
  const here = String(currentSymbol||'').toUpperCase();

  // The member's own issuer (e.g. "nabil bank") and all symbols sharing that
  // name (its mutual funds, debentures, promoter shares) are NOT "other"
  // companies, so collect those cores to exclude.
  const ownCores = new Set();
  for(const c of COMPANIES){
    if(String(c.symbol||'').toUpperCase() === here){
      const cc = coreName(c.companyName || c.securityName || '');
      if(cc) ownCores.add(cc);
    }
  }

  const byCore = new Map();  // issuer core -> chosen representative company
  for(const c of COMPANIES){
    const sym = String(c.symbol||'');
    if(!sym || sym.toUpperCase() === here) continue;
    const core = coreName(c.companyName || c.securityName || '');
    if(!core || ownCores.has(core)) continue;
    let hit = false;
    // Require a reasonably distinctive core to avoid matching generic words.
    const distinctive = core.includes(' ') || core.length >= 6;
    if(core.length >= 5 && distinctive && desc.includes(core)) hit = true;
    if(!hit && sym.length >= 4){
      const tok = sym.toLowerCase().replace(/[.*+?^${}()|[\]\\]/g,'\\$&');
      if(new RegExp('\\b'+tok+'\\b').test(desc)) hit = true;
    }
    if(!hit) continue;
    const prev = byCore.get(core);
    if(!prev || preferSym(sym, String(prev.symbol||''))) byCore.set(core, c);
  }
  return [...byCore.values()];
}

// ---- Level 3: one member's details + photo + bio-detected connections ----
function showMember(symbol, members, i){
  const m = members[i];
  const name = memberName(m, i);
  setCrumbs([
    {label:'Companies', onclick: showCompanies},
    {label: symbol, onclick: () => showBoard(symbol)},
    {label: name},
  ]);
  const photo = m.memberPhotoPath
    ? `BoardOfDirectorsImage?symbol=${encodeURIComponent(symbol)}&index=${i}` : '';
  const img = photo
    ? `<img src="${photo}" alt="" onerror="this.replaceWith(Object.assign(document.createElement('div'),{className:'muted',textContent:'No photo'}))">`
    : `<div class="muted">No photo</div>`;
  const rows = Object.entries(m)
    .filter(([,v]) => v !== null && v !== '' && typeof v !== 'object')
    .map(([k,v]) => `<tr><td class="k">${esc(k)}</td><td>${esc(v)}</td></tr>`).join('');

  const found = connectionsFromBio(m.description, symbol);
  const connHtml = found.length
    ? `<div class="chips">` + found.map(c =>
        `<span class="chip" data-sym="${esc(c.symbol)}">
           <span class="csym">${esc(c.symbol)}</span> ${esc(c.companyName||c.securityName||'')}
         </span>`).join('') + `</div>`
    : `<p class="muted">No other listed company detected in this member's bio.</p>`;

  view.innerHTML = `<div class="detail">${img}
      <table class="kv">${rows || '<tr><td class="muted">No fields.</td></tr>'}</table></div>
    <div class="conn">
      <h3>Possible connections to other listed companies <span class="muted">(from bio)</span></h3>
      ${connHtml}
    </div>`;
  view.querySelectorAll('.chip[data-sym]').forEach(ch =>
    ch.onclick = () => showBoard(ch.dataset.sym));
}

showCompanies();
</script>
</body>
</html>"""


@app.get("/whorthey", response_class=HTMLResponse, tags=["company"])
async def whorthey():
    """Drill-down browser: companies -> board members -> member details + photo.

    A self-contained page that lazily calls /CompanyList, /BoardOfDirectors and
    /BoardOfDirectorsImage as you navigate, so nothing heavy is fetched up front.
    """
    return HTMLResponse(_WHORTHEY_PAGE)


@app.get("/PromoterShares", tags=["company-type"])
async def promoter_shares():
    return await _call(nepse.getPromoterShares())

@app.get("/Classification", tags=["company-type"])
async def classification():
    return await _call(nepse.getClassification())

@app.get("/Debenture", tags=["company-type"])
async def debenture():
    return await _call(nepse.getDebenture())

@app.get("/GovBonds", tags=["company-type"])
async def gov_bonds():
    return await _call(nepse.getGovBonds())

# =============================================================================
# Per-scrip data  (GET, some POST under the hood)
# =============================================================================
@app.get("/DailyScripPriceGraph", tags=["scrip"])
async def daily_scrip_price_graph(symbol: str = Query(..., description="Scrip symbol")):
    return await _call(nepse.getDailyScripPriceGraph(symbol))


@app.get("/CompanyPriceVolumeHistory", tags=["scrip"])
async def company_price_volume_history(
    symbol: str = Query(..., description="Scrip symbol"),
    start_date: str | None = Query(None, description="YYYY-MM-DD (default: 1 year ago)"),
    end_date: str | None = Query(None, description="YYYY-MM-DD (default: today)"),
):
    return await _call(
        nepse.getCompanyPriceVolumeHistory(symbol, start_date=start_date, end_date=end_date)
    )


@app.get("/MarketDepth", tags=["scrip"])
async def market_depth(symbol: str = Query(..., description="Scrip symbol")):
    depth = await _call(nepse.getSymbolMarketDepth(symbol))
    if depth is None:
        # NEPSE serves market depth only while the market is open.
        raise HTTPException(
            status_code=404,
            detail=f"No market depth for {symbol.upper()} (market closed or no open orders).",
        )
    return depth


# =============================================================================
# Price / floor sheets  (GET, POST under the hood)
# =============================================================================
@app.get("/PriceVolumeHistory", tags=["floorsheet"])
async def price_volume_history(
    business_date: str | None = Query(None, description="YYYY-MM-DD (default: latest)"),
):
    """Today's-price table for a given business date."""
    return await _call(nepse.getPriceVolumeHistory(business_date=business_date))


@app.get("/FloorSheet", tags=["floorsheet"])
async def floor_sheet():
    """Full floor sheet for the current trading day.

    Served from the live collector once it holds the whole day (after the close);
    otherwise downloaded page by page, paced by the rate limiter (slow: ~2-3 s a page).
    """
    if live and live.complete_for(live.day):
        return live.as_nepse_rows(live.day)
    return await _call(nepse.getFloorSheet())


@app.get("/LiveFloorSheet", tags=["floorsheet"])
async def live_floor_sheet(
    symbol: str | None = Query(None, description="Scrip symbol, e.g. NABIL"),
    business_date: str | None = Query(None, description="YYYY-MM-DD (default: latest captured day)"),
    buyer: int | None = Query(None, description="Buyer broker number"),
    seller: int | None = Query(None, description="Seller broker number"),
    after_contract: int | None = Query(None, description="Only trades with a higher contract id "
                                       "(pass the previous response's next_after_contract to get just the new ones)"),
    limit: int = Query(500, ge=1, le=5000),
    newest_first: bool = Query(False),
):
    """Trades captured by the live collector (NEPSE hides brokers until the close).

    Reads the local store only, so calling it often costs NEPSE nothing.
    """
    if not live:
        raise HTTPException(status_code=503, detail="Live floorsheet collector is disabled (LIVE_FLOORSHEET=0).")
    return live.query(business_date=business_date, symbol=symbol, buyer=buyer, seller=seller,
                      after_contract=after_contract, limit=limit, newest_first=newest_first)


@app.get("/LiveFloorSheetStatus", tags=["floorsheet"])
async def live_floor_sheet_status():
    """Collector state: last poll, trades stored, backfill progress, rate-limiter counters."""
    if not live:
        raise HTTPException(status_code=503, detail="Live floorsheet collector is disabled (LIVE_FLOORSHEET=0).")
    return live.status()


@app.get("/FloorSheetOf", tags=["floorsheet"])
async def floor_sheet_of(
    symbol: str = Query(..., description="Scrip symbol"),
    business_date: str | None = Query(
        None,
        description="YYYY-MM-DD (default: today). NEPSE only serves the current "
        "trading day, so any other date returns an empty list.",
    ),
):
    """Floor sheet of one scrip for the current trading day.

    NEPSE removed the historical per-company floorsheet API, so only the
    current trading day's data is available; older dates return [].
    """
    return await _call(nepse.getFloorSheetOf(symbol, business_date=business_date))


@app.get("/BrokerList", tags=["members"])
async def broker_list():
    return await _call(nepse.getBroker())

@app.get("/StockDealerList", tags=["members"])
async def stock_dealer_list():
    return await _call(nepse.getStockDealer())


@app.get("/NewsAlerts", tags=["news"])
async def news_alerts(
    page: int = Query(0, ge=0, description="0-based page index"),
    size: int = Query(20, ge=1, le=100, description="Items per page (max 100)"),
    category: str | None = Query(
        None, description="Filter by category, e.g. IPO_LISTING. See /NewsCategories."
    ),
):
    """Cleaned + paginated NEPSE news & alerts (HTML stripped, auto-classified)."""
    data = await _cached("newsAlerts", lambda: nepse.getNewsAlerts())
    return paginate(data, page, size, clean_news_alert, category=category)


@app.get("/CorporateDisclosure", tags=["news"])
async def corporate_disclosure(
    page: int = Query(0, ge=0, description="0-based page index"),
    size: int = Query(20, ge=1, le=100, description="Items per page (max 100)"),
    category: str | None = Query(
        None, description="Filter by category, e.g. BOOK_CLOSE. See /NewsCategories."
    ),
):
    """Cleaned + paginated corporate disclosures (HTML stripped, auto-classified)."""
    data = await _cached("corporateDisclosure", lambda: nepse.getCorporateDisclosure())
    return paginate(data, page, size, clean_disclosure, category=category)


@app.get("/NewsCategories", tags=["news"])
async def news_categories():
    """The set of category labels assigned by the news/disclosure classifier."""
    return {"categories": list_categories()}

if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="0.0.0.0", port=7000, reload=True)
