---
name: site-api-proxy
description: Build a local FastAPI proxy over a website's internal data APIs, signing in with credentials the user supplies. Use when the user gives a site login (username and password) plus API URLs, or asks to turn a logged-in website into local API endpoints, add endpoints to such a proxy, or fix its login or session handling.
---

# Build an authenticated API proxy from user credentials

The result is one FastAPI app that signs in with the user's account, keeps the session,
and exposes the site's data APIs as clean local endpoints.
Working example in this project: `main.py` (upstream list in `api.md`).

## Inputs

| Input | Needed | If missing |
|---|---|---|
| Site base URL | Yes | Ask |
| Username and password | Yes | Ask the user to put them in `.env` |
| API URLs to expose | Yes | Ask for a list, or for requests copied from browser dev tools |
| POST body examples | For POST APIs | Read them from the site's JavaScript |

## Rules

- Use only an account the user owns or is allowed to use. Do not get around a CAPTCHA,
  OTP, paywall or rate limit. If login needs one of these, stop and tell the user.
- Credentials live in `.env` only. Never put them in code, docs, test scripts, logs,
  command lines or replies. If the user pastes them in chat, write them to `.env`.
- Add `.env` to `.gitignore`.
- Read `.env` with `dotenv_values`, not environment variables: on Windows `USERNAME`
  is the OS account name and would override the file.
- Send credentials only to the site the user named, over HTTPS.
- Call only read APIs while testing. Ask before calling anything that changes data
  (orders, payments, profile edits, deletes).
- Bind the server to `127.0.0.1`. The proxy has no authentication of its own.

## Workflow

1. **Collect the URLs.** For each: method, path, query parameters, JSON body. Drop the
   `_` cache-buster from parameters. Watch for HTML entity damage in pasted URLs
   (`&sectorId` turning into `§orId`, `&divid` into `÷nd`); trust the link target.
2. **Check the hosts.** The base URL in the code, the URL list and the account must all
   be the same site. If they differ, ask which one is right.
3. **Inspect the login.** Fetch the login page. Note the form action, field names,
   hidden fields (CSRF token) and cookies. If there is no form, find the JSON login
   call in the site's scripts.
4. **Probe the login** with a throwaway script in the scratchpad that reads `.env`.
   Identify the proof of success (a session cookie or a token). Try a wrong-password
   result only if the user agrees, as it can lock the account.
5. **Probe a few GET APIs** with the session. Note status codes and response shape.
6. **Record the expired-session signal:** call an API without a session (401, 302 to
   login, or 200 with the login HTML).
7. **Write `main.py`** from the template below.
8. **Call every endpoint** through the running proxy and report a table of results.
   List anything not tested. A 204 or empty list is not a failure by itself.
9. **Delete throwaway files** that hold cookies or tokens.

## Template

`requirements.txt`: `fastapi`, `uvicorn`, `httpx`, `python-dotenv`

`.env`:

```
username=
password=
```

`main.py` (change the marked constants to match what step 3 found):

```python
import asyncio
import re
import time
from pathlib import Path
from typing import Any, Optional

import httpx
from dotenv import dotenv_values
from fastapi import FastAPI, HTTPException, Response

# --- change per site ---------------------------------------------------------
BASE_URL = "https://example.com"
LOGIN_PAGE = "/Account/Login"
LOGIN_POST = "/Account/Login"
USER_FIELD, PASS_FIELD = "UserName", "Password"
CSRF_FIELD = "__RequestVerificationToken"   # None if the form has no token
SESSION_COOKIE = ".AspNetCore.Identity.Application"
# -----------------------------------------------------------------------------

_env = dotenv_values(Path(__file__).with_name(".env"))


class SiteClient:
    def __init__(self) -> None:
        self._http = httpx.AsyncClient(
            base_url=BASE_URL, timeout=60, follow_redirects=False
        )
        self._lock = asyncio.Lock()
        self.generation = 0  # goes up on every successful login

    async def login(self) -> None:
        user, password = _env.get("username"), _env.get("password")
        if not user or not password:
            raise HTTPException(500, "username/password missing from .env")
        self._http.cookies.clear()
        data = {USER_FIELD: user, PASS_FIELD: password}
        page = await self._http.get(LOGIN_PAGE)
        if CSRF_FIELD:
            # Assumes name comes before value in the hidden input.
            match = re.search(
                rf'name="{CSRF_FIELD}"[^>]*value="([^"]+)"', page.text
            )
            if not match:
                raise HTTPException(502, "Could not read the login form")
            data[CSRF_FIELD] = match.group(1)
        resp = await self._http.post(LOGIN_POST, data=data)
        if SESSION_COOKIE not in self._http.cookies:
            raise HTTPException(401, f"Login failed (HTTP {resp.status_code})")
        self.generation += 1

    async def ensure_login(self, seen: int) -> None:
        """Log in once, even if many requests find the session expired together."""
        async with self._lock:
            if self.generation == seen:
                await self.login()

    @staticmethod
    def expired(resp: httpx.Response) -> bool:
        if resp.status_code == 401:
            return True
        location = resp.headers.get("location", "").lower()
        return resp.status_code in (301, 302) and "/login" in location

    async def request(
        self, method: str, path: str, params: Optional[dict] = None, json: Any = None
    ) -> Response:
        params = {k: v for k, v in (params or {}).items() if v is not None}
        if method == "GET":
            params["_"] = int(time.time() * 1000)
        try:
            if self.generation == 0:
                await self.ensure_login(0)
            for attempt in range(2):
                seen = self.generation
                resp = await self._http.request(
                    method, path, params=params, json=json,
                    headers={"X-Requested-With": "XMLHttpRequest"},
                )
                if not self.expired(resp):
                    break
                if attempt == 0:
                    await self.ensure_login(seen)
        except httpx.HTTPError as exc:
            raise HTTPException(502, f"Upstream request failed: {exc}") from exc
        if self.expired(resp):
            raise HTTPException(401, "Session could not be renewed")
        if resp.status_code == 204 or not resp.content:
            return Response(status_code=204)
        return Response(
            content=resp.content,
            status_code=resp.status_code,
            media_type=resp.headers.get("content-type", "application/json"),
        )


client = SiteClient()
app = FastAPI(title="Site API proxy")


@app.get("/items")
async def items(companyId: int, pageNo: int = 1):
    return await client.request(
        "GET", "/api/GetItems", params={"companyId": companyId, "pageNo": pageNo}
    )
```

## Other login styles

| Site uses | Change |
|---|---|
| JSON login returning a token | Post `json=`, store the token, send `Authorization: Bearer ...` |
| Refresh token | Refresh first, full login only if that fails |
| Expired session answered with 200 and login HTML | Extend `expired()` to check content type and body |
| CSRF header on POSTs | Read the token after login and add the header |
| CAPTCHA or OTP on each login | Stop; ask the user how they want to proceed |

## Endpoint conventions

- One route per upstream API, grouped with `APIRouter` by site section.
- Keep upstream parameter names; use values from the URL list as defaults.
  Make ids required.
- Use enums for fixed choices and Pydantic models for POST bodies.
- Generate repeated routes (same parameters) with a helper function.
- Return upstream body, status and content type unchanged.
- Add `GET /health`, a forced-login `POST /session/login`, and a `/` page linking
  to every route (see `main.py`).

## Run

```
pip install -r requirements.txt
python -m uvicorn main:app --host 127.0.0.1 --port 8010
```

## Report when done

Say what was built, where to open it, which endpoints were tested and their results,
which were not tested, and any assumption about parameter values. Remind the user to
check that the site's terms allow automated access before sharing the proxy.
