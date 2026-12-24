"""FastAPI proxy for the Vision Pro (pro.kalashstock.com.np) data APIs.

Logs in with the credentials in .env, keeps the session cookie, and re-logs in
automatically when the session expires. Every endpoint returns the upstream
JSON unchanged.

Run:  uvicorn main:app --reload
Docs: http://127.0.0.1:8000/docs
"""

import asyncio
import re
import time
from contextlib import asynccontextmanager
from enum import Enum
from html import escape
from pathlib import Path
from typing import Any, Optional
from urllib.parse import quote, urlencode

import httpx
from dotenv import dotenv_values
from fastapi import APIRouter, FastAPI, HTTPException, Response
from fastapi.responses import HTMLResponse
from fastapi.routing import APIRoute
from pydantic import BaseModel, Field

BASE_URL = "https://pro.kalashstock.com.np"
LOGIN_PATH = "/Account/Login?ReturnUrl=%2F"

# Read the file directly: on Windows the USERNAME environment variable is the
# OS account name and would shadow the `username` key in .env.
_env = dotenv_values(Path(__file__).with_name(".env"))
USERNAME = _env.get("username") or _env.get("USERNAME")
PASSWORD = _env.get("password") or _env.get("PASSWORD")


class VisionClient:
    """Authenticated session against the Vision Pro site."""

    def __init__(self) -> None:
        self._http = httpx.AsyncClient(
            base_url=BASE_URL,
            timeout=60,
            follow_redirects=False,
            headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64)"},
        )
        self._login_lock = asyncio.Lock()
        self.logged_in_at: Optional[float] = None

    async def close(self) -> None:
        await self._http.aclose()

    async def login(self) -> None:
        if not USERNAME or not PASSWORD:
            raise HTTPException(500, "username/password missing from .env")
        self._http.cookies.clear()
        page = await self._http.get("/account/login?ReturnUrl=%2F")
        match = re.search(
            r'name="__RequestVerificationToken"[^>]*value="([^"]+)"', page.text
        )
        if not match:
            raise HTTPException(502, "Could not read the login form from the site")
        resp = await self._http.post(
            LOGIN_PATH,
            data={
                "__RequestVerificationToken": match.group(1),
                "ReturnUrl": "/",
                "UserName": USERNAME,
                "Password": PASSWORD,
                "RememberMe": "false",
            },
        )
        # Success is a 302 away from the login page plus the identity cookie.
        if ".AspNetCore.Identity.Application" not in self._http.cookies:
            self.logged_in_at = None
            raise HTTPException(
                401, f"Login to Vision Pro failed (HTTP {resp.status_code})"
            )
        self.logged_in_at = time.time()

    async def _ensure_login(self, stale_since: Optional[float]) -> None:
        """Log in unless another request already refreshed the session."""
        async with self._login_lock:
            if self.logged_in_at is None or self.logged_in_at == stale_since:
                await self.login()

    @staticmethod
    def _session_expired(resp: httpx.Response) -> bool:
        if resp.status_code == 401:
            return True
        return (
            resp.status_code in (301, 302)
            and "/account/login" in resp.headers.get("location", "").lower()
        )

    async def request(
        self,
        method: str,
        path: str,
        params: Optional[dict] = None,
        json: Any = None,
    ) -> Response:
        if self.logged_in_at is None:
            await self._ensure_login(None)

        params = {k: v for k, v in (params or {}).items() if v is not None}
        if method == "GET":
            params["_"] = int(time.time() * 1000)  # cache buster, as the site sends
        headers = {
            "X-Requested-With": "XMLHttpRequest",
            "Accept": "application/json, text/javascript, */*; q=0.01",
        }

        resp: Optional[httpx.Response] = None
        for attempt in range(2):
            seen = self.logged_in_at
            try:
                resp = await self._http.request(
                    method, path, params=params, json=json, headers=headers
                )
            except httpx.HTTPError as exc:
                raise HTTPException(502, f"Vision Pro request failed: {exc}") from exc
            if not self._session_expired(resp):
                break
            if attempt == 0:
                await self._ensure_login(seen)
        assert resp is not None
        if self._session_expired(resp):
            raise HTTPException(401, "Vision Pro session could not be re-established")

        if resp.status_code == 204 or not resp.content:
            return Response(status_code=204)
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/json"),
        )

    async def get(self, path: str, **params: Any) -> Response:
        return await self.request("GET", path, params=params)

    async def post(self, path: str, json: Any = None, **params: Any) -> Response:
        return await self.request("POST", path, params=params, json=json)


client = VisionClient()


@asynccontextmanager
async def lifespan(_: FastAPI):
    try:
        await client.login()
    except HTTPException as exc:
        # Start anyway; the first request will retry the login.
        print(f"[vision] startup login failed: {exc.detail}")
    yield
    await client.close()


app = FastAPI(
    title="Vision Pro API",
    description="Live proxy for the Vision Pro (sharebroker34) market data APIs.",
    version="1.0.0",
    lifespan=lifespan,
)


# ---------------------------------------------------------------- enums ----
class Timeline(str, Enum):
    quarterly = "Quarterly"
    annual = "Annual"


class ChartPeriod(str, Enum):
    d1 = "1D"
    w1 = "1W"
    m1 = "1M"
    m3 = "3M"
    m6 = "6M"
    y1 = "1Y"
    y5 = "5Y"


class FinReportType(str, Enum):
    balance_sheet = "Balance Sheet"
    income_statement = "Income Statement"
    distributable_profit = "Distributable Profit"


# -------------------------------------------------------------- session ----
session = APIRouter(tags=["Session"])


@session.get("/health")
async def health():
    return {
        "status": "ok",
        "logged_in": client.logged_in_at is not None,
        "logged_in_at": client.logged_in_at,
    }


@session.post("/session/login")
async def force_login():
    """Force a fresh login to Vision Pro."""
    async with client._login_lock:
        await client.login()
    return {"logged_in": True, "logged_in_at": client.logged_in_at}


# --------------------------------------------------------------- market ----
market = APIRouter(prefix="/market", tags=["Market"])


@market.get("/indices")
async def index_subindex_latest():
    """Latest values of all indices and sub-indices."""
    return await client.get("/api/getindexsubindexlatest")


@market.get("/status")
async def market_status():
    return await client.get("/api/GetMarketStatus")


@market.get("/companies")
async def autocomplete_companies():
    """All companies (id, symbol, name) used by the site's search box."""
    return await client.get("/api/GetAutoCompleteCompanies")


@market.post("/live/negotiate")
async def live_market_negotiate(negotiateVersion: int = 1):
    """SignalR negotiate for the live-market hub."""
    return await client.post(
        "/hubs/live-market/negotiate", negotiateVersion=negotiateVersion
    )


# ---------------------------------------------------------- fundamental ----
fundamental = APIRouter(prefix="/fundamental", tags=["Fundamental Analysis"])


@fundamental.get("/chart")
async def stock_data_for_chart(companyId: int, period: ChartPeriod = ChartPeriod.d1):
    return await client.get(
        "/api/GetStockDataForChart", companyId=companyId, period=period.value
    )


@fundamental.get("/ownership-structure")
async def ownership_structure(companyId: int):
    return await client.get("/api/GetOwnershipStructure", companyId=companyId)


@fundamental.get("/ratio-comparison")
async def fin_ratio_comparison(
    companyId: int,
    timeline: Timeline = Timeline.quarterly,
    period: str = "YTD",
    nature: str = "company",
    dataSampleCount: int = 10,
):
    return await client.get(
        "/api/GetFinRatioComparison",
        companyId=companyId,
        timeline=timeline.value,
        period=period,
        nature=nature,
        dataSampleCount=dataSampleCount,
    )


@fundamental.get("/key-financials")
async def key_financials(
    companyId: int,
    timeline: Timeline = Timeline.quarterly,
    period: str = "YTD",
    nature: str = "company",
    dataSampleCount: int = 5,
    dataPrecision: int = 1000,
    fiscalYearId: int = 0,
    quarterNo: str = "",
    comparisonType: str = "Q2Q",
):
    return await client.get(
        "/api/GetKeyFinancials",
        companyId=companyId,
        timeline=timeline.value,
        period=period,
        nature=nature,
        dataSampleCount=dataSampleCount,
        dataPrecision=dataPrecision,
        fiscalYearId=fiscalYearId,
        quarterNo=quarterNo,
        comparisonType=comparisonType,
    )


@fundamental.get("/data-points")
async def fin_data_point(
    companyId: int,
    timeline: Timeline = Timeline.quarterly,
    period: str = "YTD",
    nature: str = "company",
    reportType: str = "Key Financials",
):
    """Available fiscal years / quarters for a report type."""
    return await client.get(
        "/api/GetFinDataPoint",
        companyId=companyId,
        timeline=timeline.value,
        period=period,
        nature=nature,
        reportType=reportType,
    )


async def _fin_report(
    report_type: str,
    companyId: int,
    timeline: Timeline,
    period: str,
    nature: str,
    dataSampleCount: int,
    dataPrecision: int,
    fiscalYearId: int,
    quarterNo: str,
    comparisonType: str,
) -> Response:
    return await client.get(
        "/api/GetFinReport",
        companyId=companyId,
        reportType=report_type,
        timeline=timeline.value,
        period=period,
        nature=nature,
        dataSampleCount=dataSampleCount,
        dataPrecision=dataPrecision,
        fiscalYearId=fiscalYearId,
        quarterNo=quarterNo,
        comparisonType=comparisonType,
    )


def _add_fin_report_route(path: str, report_type: FinReportType) -> None:
    async def endpoint(
        companyId: int,
        timeline: Timeline = Timeline.quarterly,
        period: str = "YTD",
        nature: str = "company",
        dataSampleCount: int = 5,
        dataPrecision: int = 1000,
        fiscalYearId: int = 0,
        quarterNo: str = "",
        comparisonType: str = "Q2Q",
    ):
        return await _fin_report(
            report_type.value, companyId, timeline, period, nature,
            dataSampleCount, dataPrecision, fiscalYearId, quarterNo, comparisonType,
        )

    endpoint.__name__ = path.strip("/").replace("-", "_")
    fundamental.add_api_route(path, endpoint, methods=["GET"], summary=report_type.value)


_add_fin_report_route("/balance-sheet", FinReportType.balance_sheet)
_add_fin_report_route("/income-statement", FinReportType.income_statement)
_add_fin_report_route("/distributable-profit", FinReportType.distributable_profit)


class FinancialComparisonRequest(BaseModel):
    companies: str = Field(
        "", description="Stock symbols joined with '|', e.g. 'NABIL|NICA'"
    )
    sector: Any = Field(None, description="Sector id as used on the site")
    timeline: str = "Quarterly"
    period: str = "YTD"
    nature: str = "company"
    dataSampleCount: int = 1
    dataPrecision: int = 1000
    fiscalYearId: Any = 0
    quarterNo: Optional[str] = ""
    comparisonType: str = "Q2Q"
    reportType: str = "Key Financials"


@fundamental.post("/comparison")
async def financial_comparison(body: FinancialComparisonRequest):
    return await client.post("/api/GetFinancialComparison", json=body.model_dump())


@fundamental.get("/dividend-analysis")
async def dividend_analysis(
    sectorId: int = 2, companyId: int = 0, dividendType: str = "total"
):
    return await client.get(
        "/api/GetDividendAnalysis",
        sectorId=sectorId,
        companyId=companyId,
        dividendType=dividendType,
    )


@fundamental.get("/signals")
async def fundamental_signals(sectorId: int = 2, timeline: Timeline = Timeline.quarterly):
    return await client.get(
        "/api/GetFundamentalSignals", sectorId=sectorId, timeline=timeline.value
    )


@fundamental.get("/screener-filters")
async def fundamental_screener_filters(templateId: int = 5):
    return await client.get("/api/GetScreenerFiltersByTemplate", templateId=templateId)


# ------------------------------------------------------------ technical ----
technical = APIRouter(prefix="/technical", tags=["Technical Analysis"])


@technical.get("/pivot-points")
async def technical_data_list():
    """Pivot point screener data for all stocks."""
    return await client.get("/api/GetTechnicalDataList")


@technical.get("/screener-filters")
async def technical_screener_filters(templateId: int = 4):
    return await client.get("/api/GetScreenerFiltersByTemplate", templateId=templateId)


# --------------------------------------------------------- mutual funds ----
mutual = APIRouter(prefix="/mutual-funds", tags=["Mutual Funds"])


@mutual.get("/nav-statement")
async def mutual_fund_nav_statement(
    companyId: int,
    reportType: str = "NAV Statement",
    timeline: str = "Monthly",
    period: str = "",
    nature: str = "company",
    dataSampleCount: int = 5,
    dataPrecision: int = 1,
):
    return await client.get(
        "/api/GetMutualFundFinReport",
        companyId=companyId,
        reportType=reportType,
        timeline=timeline,
        period=period,
        nature=nature,
        dataSampleCount=dataSampleCount,
        dataPrecision=dataPrecision,
    )


@mutual.get("/holdings")
async def mutual_fund_stock_holdings(companyId: int, itemsCount: int = 0):
    return await client.get(
        "/api/GetMutualFundStockHoldings", companyId=companyId, itemsCount=itemsCount
    )


@mutual.get("/holdings-changes")
async def stock_wise_mutual_fund_holdings(
    companyId: int, fiscalYearId: int = 0, monthBsId: int = 0
):
    return await client.get(
        "/api/GetStockWiseMutualFundStockHoldings",
        companyId=companyId,
        fiscalYearId=fiscalYearId,
        monthBsId=monthBsId,
    )


@mutual.get("/portfolio")
async def mutual_fund_assets_allocation(companyId: int):
    return await client.get("/api/GetMutualFundAssetsAllocation", companyId=companyId)


class ScreenerFilter(BaseModel):
    Key: str
    CompareType: str
    Value1: Optional[str] = None
    Value2: Optional[str] = None


class MutualFundScreenerRequest(BaseModel):
    companyId: int = 0
    companies: str = Field("", description="Company ids joined with '|'")
    fundManagerId: int = 0
    sortAsc: bool = True
    sortBy: str = "Stock Symbol"
    includeSectorAllocation: bool = True
    customFilters: Optional[list[ScreenerFilter]] = None


@mutual.post("/screener")
async def mutual_fund_screener(body: MutualFundScreenerRequest = MutualFundScreenerRequest()):
    return await client.post("/api/GetMutualFundScreener", json=body.model_dump())


# ---------------------------------------------------- corporate actions ----
corporate = APIRouter(prefix="/corporate-actions", tags=["Corporate Actions"])


@corporate.get("/dividends")
async def dividends(
    companyId: int = -1,
    fiscalYearId: int = 0,
    sectorId: int = 0,
    pageNo: int = 1,
    itemsPerPage: int = 10,
    pagePerDisplay: int = 5,
):
    return await client.get(
        "/api/GetDividends",
        companyId=companyId,
        fiscalYearId=fiscalYearId,
        sectorId=sectorId,
        pageNo=pageNo,
        itemsPerPage=itemsPerPage,
        pagePerDisplay=pagePerDisplay,
    )


@corporate.get("/right-shares")
async def corporate_right_shares(
    companyId: int = -1,
    fiscalYearId: int = 0,
    sectorId: int = 0,
    pageNo: int = 1,
    itemsPerPage: int = 10,
    pagePerDisplay: int = 5,
):
    return await client.get(
        "/api/CorporateAction/GetRightShares",
        companyId=companyId,
        fiscalYearId=fiscalYearId,
        sectorId=sectorId,
        pageNo=pageNo,
        itemsPerPage=itemsPerPage,
        pagePerDisplay=pagePerDisplay,
    )


@corporate.get("/agms")
async def agms(
    companyId: int = 0,
    fiscalYearId: int = 0,
    sectorId: int = 0,
    pageNo: int = 1,
    itemsPerPage: int = 10,
    pagePerDisplay: int = 5,
):
    """AGM / SGM announcements."""
    return await client.get(
        "/api/CorporateAction/GetAgms",
        companyId=companyId,
        fiscalYearId=fiscalYearId,
        sectorId=sectorId,
        pageNo=pageNo,
        itemsPerPage=itemsPerPage,
        pagePerDisplay=pagePerDisplay,
    )


@corporate.get("/auctions")
async def corporate_auctions(
    companyId: int = -1,
    fiscalYearId: int = 0,
    sectorId: int = 0,
    shareType: str = "ordinary",
    pageNo: int = 1,
    itemsPerPage: int = 10,
    pagePerDisplay: int = 5,
):
    return await client.get(
        "/api/CorporateAction/GetAuctions",
        companyId=companyId,
        fiscalYearId=fiscalYearId,
        sectorId=sectorId,
        shareType=shareType,
        pageNo=pageNo,
        itemsPerPage=itemsPerPage,
        pagePerDisplay=pagePerDisplay,
    )


@corporate.get("/merger-acquisitions")
async def merger_acquisitions(
    pageNo: int = 1,
    itemsPerPage: int = 10,
    pagePerDisplay: int = 5,
    cultureCode: str = "en-US",
    companyId: int = 0,
    sectorId: int = 0,
    action: str = "",
    status: int = 0,
    isActive: int = 2,
):
    return await client.get(
        "/api/CorporateAction/GetMergerAcquisitions",
        pageNo=pageNo,
        itemsPerPage=itemsPerPage,
        pagePerDisplay=pagePerDisplay,
        cultureCode=cultureCode,
        companyId=companyId,
        sectorId=sectorId,
        action=action,
        status=status,
        isActive=isActive,
    )


@corporate.get("/ipo-lock-in-period")
async def ipo_lock_in_period(
    sectorId: int = 0,
    status: str = "locked",
    pageNo: int = 1,
    itemsPerPage: int = 10,
    pagePerDisplay: int = 5,
):
    return await client.get(
        "/api/CorporateAction/GetIpoLockInPeriod",
        sectorId=sectorId,
        status=status,
        pageNo=pageNo,
        itemsPerPage=itemsPerPage,
        pagePerDisplay=pagePerDisplay,
    )


# ---------------------------------------------- investment opportunities ----
investment = APIRouter(prefix="/investment", tags=["Investment Opportunities"])


def _add_paged_route(path: str, upstream: str, summary: str) -> None:
    async def endpoint(pageNo: int = 1, itemsPerPage: int = 10, pagePerDisplay: int = 5):
        return await client.get(
            upstream, pageNo=pageNo, itemsPerPage=itemsPerPage, pagePerDisplay=pagePerDisplay
        )

    endpoint.__name__ = "investment_" + path.strip("/").replace("-", "_")
    investment.add_api_route(path, endpoint, methods=["GET"], summary=summary)


_add_paged_route("/ipos", "/api/GetIpos", "IPO")
_add_paged_route("/fpos", "/api/GetFpos", "FPO")
_add_paged_route("/right-shares", "/api/GetRightShares", "Right shares")
_add_paged_route("/bonds", "/api/GetBonds", "Bonds / Debentures")


@investment.get("/auctions", summary="Auction")
async def investment_auctions(
    pageNo: int = 1,
    itemsPerPage: int = 10,
    pagePerDisplay: int = 5,
    shareType: str = "ordinary",
):
    return await client.get(
        "/api/GetAuctions",
        pageNo=pageNo,
        itemsPerPage=itemsPerPage,
        pagePerDisplay=pagePerDisplay,
        shareType=shareType,
    )


for _router in (session, market, fundamental, technical, mutual, corporate, investment):
    app.include_router(_router)


# ------------------------------------------------------------ base page ----
# Example values used to build working links for endpoints that need an id.
_EXAMPLE_COMPANY_ID = 596
_EXAMPLE_FUND_ID = {"/mutual-funds/portfolio": 1082}
_DEFAULT_FUND_ID = 1096


def _example_query(route: APIRoute) -> str:
    """Query string filling in the required parameters of a GET route."""
    pairs = []
    for param in route.dependant.query_params:
        if not param.field_info.is_required():
            continue
        if param.name == "companyId":
            if route.path.startswith("/mutual-funds"):
                value = _EXAMPLE_FUND_ID.get(route.path, _DEFAULT_FUND_ID)
            else:
                value = _EXAMPLE_COMPANY_ID
        else:
            value = ""
        pairs.append((param.name, value))
    return ("?" + urlencode(pairs)) if pairs else ""


def _render_index() -> str:
    groups: dict[str, list[str]] = {}
    for route in app.routes:
        if not isinstance(route, APIRoute) or not route.include_in_schema:
            continue
        tag = str(route.tags[0]) if route.tags else "Other"
        method = sorted(route.methods)[0]
        label = escape(route.summary or route.name.replace("_", " ").capitalize())
        docs_href = f"/docs#/{quote(tag)}/{route.unique_id}"
        if method == "GET":
            href = route.path + _example_query(route)
            note = ""
        else:
            # A plain link cannot send a POST, so point at the interactive docs.
            href = docs_href
            note = ' <span class="note">opens in docs (POST)</span>'
        groups.setdefault(tag, []).append(
            f'<tr><td><span class="m {method.lower()}">{method}</span></td>'
            f'<td><a href="{escape(href)}">{escape(route.path)}</a>{note}</td>'
            f"<td>{label}</td>"
            f'<td><a class="docs" href="{escape(docs_href)}">docs</a></td></tr>'
        )

    sections = "".join(
        f"<h2>{escape(tag)}</h2><table>{''.join(rows)}</table>"
        for tag, rows in groups.items()
    )
    total = sum(len(rows) for rows in groups.values())
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(app.title)}</title>
<style>
  body {{ font-family: system-ui, -apple-system, "Segoe UI", sans-serif; margin: 0;
         background: #f6f7f9; color: #1c2430; }}
  main {{ max-width: 960px; margin: 0 auto; padding: 32px 20px 60px; }}
  h1 {{ margin: 0 0 6px; font-size: 26px; }}
  p.lead {{ margin: 0 0 24px; color: #5a6676; }}
  h2 {{ font-size: 15px; text-transform: uppercase; letter-spacing: .06em;
        color: #5a6676; margin: 28px 0 8px; }}
  table {{ width: 100%; border-collapse: collapse; background: #fff;
           border: 1px solid #e1e5ea; border-radius: 8px; overflow: hidden; }}
  td {{ padding: 9px 12px; border-top: 1px solid #eef0f3; font-size: 14px; }}
  tr:first-child td {{ border-top: 0; }}
  td:first-child {{ width: 56px; }}
  td:nth-child(2) {{ font-family: ui-monospace, Consolas, monospace; }}
  td:nth-child(3) {{ color: #5a6676; }}
  td:last-child {{ width: 40px; text-align: right; }}
  a {{ color: #0b5cd6; text-decoration: none; }}
  a:hover {{ text-decoration: underline; }}
  .m {{ display: inline-block; min-width: 40px; text-align: center; font-size: 11px;
        font-weight: 700; padding: 3px 6px; border-radius: 4px; color: #fff; }}
  .get {{ background: #1f8f4d; }}
  .post {{ background: #b86a00; }}
  .note {{ font-family: system-ui, sans-serif; font-size: 12px; color: #8a94a3; }}
  a.docs {{ font-size: 12px; }}
</style>
</head>
<body>
<main>
  <h1>{escape(app.title)}</h1>
  <p class="lead">{total} endpoints. GET links open live data; links needing an id use
  example company {_EXAMPLE_COMPANY_ID} (mutual funds: {_DEFAULT_FUND_ID}).
  Full interactive reference: <a href="/docs">/docs</a>.</p>
  {sections}
</main>
</body>
</html>"""


@app.get("/", response_class=HTMLResponse, include_in_schema=False)
async def index() -> str:
    """Base page linking to every available endpoint."""
    return _render_index()


if __name__ == "__main__":
    import uvicorn

    uvicorn.run("main:app", host="127.0.0.1", port=8000)
