# SOP: Vision Pro FastAPI proxy

Dec 21, 2026 

## Purpose and scope

The proxy is a single FastAPI application, `main.py`, that exposes 36 local endpoints returning live data from the Vision Pro site (`visionpro.sharebroker34.com`). It signs in to the site with one account, keeps that session, and forwards each request to the matching Vision Pro API.

This SOP covers three things: how the proxy was built, how a request travels through it, and how to run and maintain it. It is written for whoever operates or extends the proxy later.

The proxy has not yet been run end to end against the live site. The section “Verification status and known limits” lists exactly what has and has not been checked.

## Prerequisites

| Item          | Requirement                                                                              |
| ------------- | ---------------------------------------------------------------------------------------- |
| Python        | 3.10 or later (built on 3.10.0)                                                          |
| Packages      | `fastapi`, `uvicorn`, `httpx`, `python-dotenv`, listed in `requirements.txt`   |
| Account       | A working Vision Pro login                                                               |
| `.env` file | In the same folder as `main.py`, with two lines: `username=...` and `password=...` |
| `api.md`    | The list of upstream Vision Pro URLs the endpoints were built from                       |
| Network       | Outbound HTTPS access to `visionpro.sharebroker34.com`                                 |
| Local port    | One free port; 8000 was already taken on the build machine                               |

Keep `.env` out of version control and out of shared folders. It holds the account password in plain text.

## How it was built

The build followed nine steps. Repeat them in this order to rebuild the proxy or to build one for a similar site.

1. **Collect the upstream URLs.** `api.md` lists every Vision Pro API to expose, grouped by site section: fundamental analysis, technical analysis, mutual funds, corporate actions and investment opportunities.
2. **Read the credentials.** `.env` supplies the `username` and `password` used for the site login.
3. **Inspect the login page.** A request to the site root redirects to `/account/login`. That page is a standard ASP.NET Core form. It posts to `/Account/Login` with the fields `UserName`, `Password`, `RememberMe`, `ReturnUrl` and a hidden `__RequestVerificationToken`, and it sets an anti-forgery cookie.
4. **Test the login with a throwaway script.** The script loaded the login page, read the token, and posted the form. The site answered with a redirect to `/PortfolioOverview` and set the `.AspNetCore.Identity.Application` session cookie. That cookie is the proof of a successful login.
5. **Call sample APIs with the session.** Seven GET APIs were called. Six returned JSON with status 200, and `GetOwnershipStructure` returned 204 (no content) for company 596.
6. **Record how an expired session looks.** Without a session, an API call sent with the header `X-Requested-With: XMLHttpRequest` returns 401. The same call without that header returns a 302 redirect to the login page.
7. **Find the POST request bodies.** `GetFinancialComparison` and `GetMutualFundScreener` take a JSON body. The field names were read from the site’s own scripts, `FinancialComparison.js` and `MutualFundScreener.js`.
8. **Write `main.py`.** It contains a session client that performs the login, one route per upstream API with the upstream parameter names and the `api.md` values as defaults, and a base page at `/`.
9. **Check the base page.** The page was rendered in-process, without starting a server. It listed 36 links, and every documentation link matched a real route.

The throwaway scripts were kept outside the project folder, in the machine’s temporary folder. One of the files there, `vp_cookies.pkl`, holds a session cookie and should be deleted.

## How the endpoints work

Every endpoint forwards the caller’s request to one Vision Pro API and returns that API’s response unchanged. The proxy adds only the login session.

### Login

1. On startup the proxy reads `username` and `password` from `.env`.
2. It loads the login page and reads the hidden `__RequestVerificationToken`.
3. It posts the login form with the token and the credentials.
4. It treats the login as successful only if the site sets the `.AspNetCore.Identity.Application` cookie.
5. It keeps the cookie in memory for all later requests. Nothing is written to disk.

If the startup login fails, the proxy still starts and prints the reason. The first incoming request then tries the login again.

### A request, step by step

1. The caller requests a local path, for example `/market/status`.
2. FastAPI checks the query parameters. A missing or badly typed parameter returns 422 before anything is sent to Vision Pro.
3. The proxy maps the path to its upstream API, for example `/api/GetMarketStatus`, and passes the parameters on under the same names.
4. For GET requests it adds a `_` timestamp parameter, as the site’s own pages do, so the response is never a cached copy.
5. It sends the request with the session cookie and the header `X-Requested-With: XMLHttpRequest`.
6. If Vision Pro answers 401, or redirects to the login page, the session has expired. The proxy logs in again and repeats the request once.
7. It returns the upstream body, status code and content type to the caller.

When several requests hit an expired session at the same moment, only one login is performed and the others reuse it.

### What the caller receives

| Situation                                         | Status | Body                                                                                            |
| ------------------------------------------------- | ------ | ----------------------------------------------------------------------------------------------- |
| Normal answer                                     | 200    | Vision Pro JSON, usually `{"responseCode": 200, "responseMessage": "Success", "result": ...}` |
| Vision Pro has no data for the request            | 204    | Empty                                                                                           |
| Missing or invalid parameter                      | 422    | FastAPI validation detail                                                                       |
| Login failed, or the session could not be renewed | 401    | `{"detail": "..."}`                                                                           |
| `.env` has no username or password              | 500    | `{"detail": "username/password missing from .env"}`                                           |
| Vision Pro unreachable or timed out (60 seconds)  | 502    | `{"detail": "Vision Pro request failed: ..."}`                                                |

An empty list inside a 200 answer is normal. It means the site has no rows for that filter, for example intraday chart data while the market is closed.

### GET and POST

Thirty-two endpoints are GET and take query parameters. Four are POST: the two that Vision Pro itself receives as JSON (`/fundamental/comparison` and `/mutual-funds/screener`), the live-market negotiate call, and the forced login.

## Endpoint reference

The proxy has 36 endpoints in seven groups. Upstream paths are relative to `https://visionpro.sharebroker34.com`. Optional parameters keep the upstream names and default to the values in `api.md`; the interactive page at `/docs` lists them all.

| Group             | Method | Local path                                 | Upstream API                                       | Required input                  |
| ----------------- | ------ | ------------------------------------------ | -------------------------------------------------- | ------------------------------- |
| Session           | GET    | `/health`                                | none (reports login state)                         |                                 |
| Session           | POST   | `/session/login`                         | `/Account/Login`                                 |                                 |
| Market            | GET    | `/market/indices`                        | `/api/getindexsubindexlatest`                    |                                 |
| Market            | GET    | `/market/status`                         | `/api/GetMarketStatus`                           |                                 |
| Market            | GET    | `/market/companies`                      | `/api/GetAutoCompleteCompanies`                  |                                 |
| Market            | POST   | `/market/live/negotiate`                 | `/hubs/live-market/negotiate`                    |                                 |
| Fundamental       | GET    | `/fundamental/chart`                     | `/api/GetStockDataForChart`                      | `companyId`                   |
| Fundamental       | GET    | `/fundamental/ownership-structure`       | `/api/GetOwnershipStructure`                     | `companyId`                   |
| Fundamental       | GET    | `/fundamental/ratio-comparison`          | `/api/GetFinRatioComparison`                     | `companyId`                   |
| Fundamental       | GET    | `/fundamental/key-financials`            | `/api/GetKeyFinancials`                          | `companyId`                   |
| Fundamental       | GET    | `/fundamental/data-points`               | `/api/GetFinDataPoint`                           | `companyId`                   |
| Fundamental       | GET    | `/fundamental/balance-sheet`             | `/api/GetFinReport` (Balance Sheet)              | `companyId`                   |
| Fundamental       | GET    | `/fundamental/income-statement`          | `/api/GetFinReport` (Income Statement)           | `companyId`                   |
| Fundamental       | GET    | `/fundamental/distributable-profit`      | `/api/GetFinReport` (Distributable Profit)       | `companyId`                   |
| Fundamental       | POST   | `/fundamental/comparison`                | `/api/GetFinancialComparison`                    | JSON body                       |
| Fundamental       | GET    | `/fundamental/dividend-analysis`         | `/api/GetDividendAnalysis`                       |                                 |
| Fundamental       | GET    | `/fundamental/signals`                   | `/api/GetFundamentalSignals`                     |                                 |
| Fundamental       | GET    | `/fundamental/screener-filters`          | `/api/GetScreenerFiltersByTemplate` (template 5) |                                 |
| Technical         | GET    | `/technical/pivot-points`                | `/api/GetTechnicalDataList`                      |                                 |
| Technical         | GET    | `/technical/screener-filters`            | `/api/GetScreenerFiltersByTemplate` (template 4) |                                 |
| Mutual funds      | GET    | `/mutual-funds/nav-statement`            | `/api/GetMutualFundFinReport`                    | `companyId`                   |
| Mutual funds      | GET    | `/mutual-funds/holdings`                 | `/api/GetMutualFundStockHoldings`                | `companyId`                   |
| Mutual funds      | GET    | `/mutual-funds/holdings-changes`         | `/api/GetStockWiseMutualFundStockHoldings`       | `companyId`                   |
| Mutual funds      | GET    | `/mutual-funds/portfolio`                | `/api/GetMutualFundAssetsAllocation`             | `companyId`                   |
| Mutual funds      | POST   | `/mutual-funds/screener`                 | `/api/GetMutualFundScreener`                     | JSON body (all fields optional) |
| Corporate actions | GET    | `/corporate-actions/dividends`           | `/api/GetDividends`                              |                                 |
| Corporate actions | GET    | `/corporate-actions/right-shares`        | `/api/CorporateAction/GetRightShares`            |                                 |
| Corporate actions | GET    | `/corporate-actions/agms`                | `/api/CorporateAction/GetAgms`                   |                                 |
| Corporate actions | GET    | `/corporate-actions/auctions`            | `/api/CorporateAction/GetAuctions`               |                                 |
| Corporate actions | GET    | `/corporate-actions/merger-acquisitions` | `/api/CorporateAction/GetMergerAcquisitions`     |                                 |
| Corporate actions | GET    | `/corporate-actions/ipo-lock-in-period`  | `/api/CorporateAction/GetIpoLockInPeriod`        |                                 |
| Investment        | GET    | `/investment/ipos`                       | `/api/GetIpos`                                   |                                 |
| Investment        | GET    | `/investment/fpos`                       | `/api/GetFpos`                                   |                                 |
| Investment        | GET    | `/investment/right-shares`               | `/api/GetRightShares`                            |                                 |
| Investment        | GET    | `/investment/auctions`                   | `/api/GetAuctions`                               |                                 |
| Investment        | GET    | `/investment/bonds`                      | `/api/GetBonds`                                  |                                 |

Company ids come from `/market/companies`, the list behind the site’s company search box. The examples in `api.md` use 596 for a listed company and 1096 and 1082 for mutual funds.

The paged endpoints (corporate actions and investment) accept `pageNo`, `itemsPerPage` and `pagePerDisplay`, defaulting to 1, 10 and 5.

### POST bodies

`/fundamental/comparison` takes these fields. `companies` holds stock symbols joined with `|`.

```json
{
  "companies": "NABIL|NICA",
  "sector": 2,
  "timeline": "Quarterly",
  "period": "YTD",
  "nature": "company",
  "dataSampleCount": 1,
  "dataPrecision": 1000,
  "fiscalYearId": 0,
  "quarterNo": "",
  "comparisonType": "Q2Q",
  "reportType": "Key Financials"
}
```

`/mutual-funds/screener` takes these fields. An empty body `{}` uses the defaults shown.

```json
{
  "companyId": 0,
  "companies": "",
  "fundManagerId": 0,
  "sortAsc": true,
  "sortBy": "Stock Symbol",
  "includeSectorAllocation": true,
  "customFilters": null
}
```

The symbols, the sector value and the `sortBy` value above are illustrative. The field names come from the site’s scripts; the accepted values have not been confirmed against the live API.

## Running and using it

1. Open a terminal in the project folder, the one holding `main.py` and `.env`.
2. Install the packages once:

   ```
   pip install -r requirements.txt
   ```
3. Start the server on a free port:

   ```
   python -m uvicorn main:app --port 8010
   ```
4. Wait for the line `Application startup complete`. If a line starting `[vision] startup login failed` appears above it, the login did not work; see Troubleshooting.
5. Open `http://127.0.0.1:8010/` in a browser.

### The base page

The page at `/` lists every endpoint as a link, grouped by section. It is generated from the application’s routes, so a newly added endpoint appears without further work.

- A GET link opens the live data directly. Links that need an id are filled with an example: company 596, mutual fund 1096, and 1082 for the portfolio.
- A POST link opens that endpoint’s entry in `/docs`, because a browser link cannot send a POST.
- Each row also has a `docs` link to the interactive reference, where parameters can be changed and the call tried.

### Example calls

```
curl "http://127.0.0.1:8010/market/status"

curl "http://127.0.0.1:8010/fundamental/key-financials?companyId=596&fiscalYearId=38&quarterNo=Q1"

curl "http://127.0.0.1:8010/investment/ipos?pageNo=1&itemsPerPage=10"

curl -X POST "http://127.0.0.1:8010/mutual-funds/screener" -H "Content-Type: application/json" -d "{}"
```

`GET /health` shows whether the proxy currently holds a login. `POST /session/login` forces a fresh one.

## Verification status and known limits

| Check                                                                               | Result                                       |
| ----------------------------------------------------------------------------------- | -------------------------------------------- |
| Login with the `.env` account (probe script)                                      | Passed                                       |
| Seven sample GET APIs called directly on the site (probe script)                    | Passed: six 200, one 204                     |
| Application starts and shuts down cleanly                                           | Passed                                       |
| Base page renders with 36 links, documentation links match real routes (in-process) | Passed                                       |
| Every endpoint called through the proxy against the live site                       | **Not done**; the test run was stopped |
| The two JSON POST endpoints                                                         | **Not done**                           |
| Live-market negotiate call                                                          | **Not done**                           |
| Automatic re-login after a session expires                                          | **Not done**                           |

Before relying on the proxy, start it and call each endpoint once, beginning with the links on the base page.

### Known limits

- The proxy has no authentication of its own. Anyone who can reach its port reads data through the Vision Pro account. Keep it on `127.0.0.1`.
- It holds one session for one account.
- It does not cache or rate-limit. Every incoming request becomes a request to Vision Pro.
- `/market/live/negotiate` only performs the SignalR handshake. The proxy does not open the live stream.
- It depends on the site’s login form and API paths. A change on the Vision Pro side can break it without warning.
- Check that the Vision Pro terms of use allow automated access and re-serving of the data before sharing the proxy with others.

## Troubleshooting

| Symptom                                              | Likely cause                                          | Fix                                                                                              |
| ---------------------------------------------------- | ----------------------------------------------------- | ------------------------------------------------------------------------------------------------ |
| `[Errno 10048]` while binding the port             | Another program is using the port                     | Start with a different port, for example `--port 8010`                                         |
| `startup login failed: Login to Vision Pro failed` | Wrong or expired password, or a locked account        | Sign in on the website with the same details, then correct `.env` and restart                  |
| `Could not read the login form from the site`      | The login page changed, or the site is down           | Open the login page in a browser and compare its fields with the `login` method in `main.py` |
| 500 `username/password missing from .env`          | `.env` is missing, misplaced or misspelled          | Put `.env` next to `main.py` with `username=` and `password=` lines                      |
| 401 on an endpoint                                   | The session could not be renewed                      | Call `POST /session/login`; if it fails, check the account                                     |
| 502 on an endpoint                                   | Network failure or a slow upstream response           | Check that the site loads, then retry                                                            |
| 422 on an endpoint                                   | A required parameter is missing or has the wrong type | Read the `detail` field, or check the endpoint in `/docs`                                    |
| 204 or an empty `result`                           | Vision Pro has no data for that filter                | Try another company, period or fiscal year                                                       |

On Windows, `USERNAME` is also a system environment variable. The proxy reads `.env` directly for this reason; do not change it to read environment variables.

## Maintenance

### Add an endpoint

1. Capture the upstream request in the browser’s developer tools on the Vision Pro site: path, method, parameters or JSON body.
2. Add a route to the matching router in `main.py`. For a simple GET:

   ```python
   @market.get("/example")
   async def example(companyId: int):
       return await client.get("/api/GetExample", companyId=companyId)
   ```
3. For a JSON POST, define a request model and pass `body.model_dump()` to `client.post`.
4. Restart the server and check that the link appears on the base page and returns data.
5. Add the upstream URL to `api.md`.

### Change the credentials

Edit `.env` and restart the server. The file is read once, at startup.
