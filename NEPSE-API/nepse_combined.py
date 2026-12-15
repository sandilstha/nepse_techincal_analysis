"""
nepse_combined.py
=================
A single, self-contained module combining the original NEPSE (Nepal Stock
Exchange) library that was previously split across four files:

    - Errors.py        -> exception classes
    - DummyIDUtils.py  -> (Async)DummyIDManager
    - TokenUtils.py    -> (Async)TokenManager + TokenParser
    - NepseLib.py      -> _Nepse / Nepse / AsyncNepse

Everything imports from this one module now, so there is no longer any need
for a `nepse` package on the path. The runtime data files (HEADERS.json,
API_ENDPOINTS.json, DUMMY_DATA.json, css.wasm) are still loaded from the
`data/` directory next to this file.
"""

import asyncio
import base64
import json
import pathlib
import time
from collections import defaultdict
from datetime import date, datetime, timedelta
from urllib.parse import quote

import httpx

# pywasm 2.2.x annotates methods with `typing.Self`, which only exists on
# Python 3.11+. On 3.10 (this project's interpreter) importing pywasm therefore
# raises AttributeError at class-definition time. These are annotations only —
# never used for runtime checks — so we backfill `typing.Self` before importing.
import typing as _typing

if not hasattr(_typing, "Self"):
    try:
        from typing_extensions import Self as _Self
    except ImportError:  # last resort: any placeholder satisfies the annotation
        _Self = _typing.Any
    _typing.Self = _Self

import pywasm
import tqdm
import tqdm.asyncio


# =============================================================================
# Errors  (was Errors.py)
# =============================================================================
class NepseInvalidServerResponse(Exception):
    pass


class NepseInvalidClientRequest(Exception):
    pass


class NepseNetworkError(Exception):
    pass


class NepseRateLimited(NepseNetworkError):
    """NEPSE answered 429 / 503: slow down."""


# =============================================================================
# Polite pacing for every request this process sends to nepalstock.com.
# =============================================================================
class RateLimiter:
    """Spaces requests out the way a person clicking through the site would.

    * one request start at a time, at least ``min_gap`` seconds apart plus a
      random 0..``jitter`` seconds, so the rhythm is irregular, not a metronome;
    * never more than ``max_per_minute`` in any rolling 60 seconds;
    * after an error (429 / 5xx / network) every request waits out a cooldown
      that doubles with each consecutive failure (5 s, 10 s, 20 s ... 5 min).

    Tune with env vars NEPSE_MIN_GAP, NEPSE_JITTER, NEPSE_MAX_PER_MINUTE.
    """

    def __init__(self, min_gap=None, jitter=None, max_per_minute=None):
        import os

        self.min_gap = float(min_gap if min_gap is not None else os.environ.get("NEPSE_MIN_GAP", 1.5))
        self.jitter = float(jitter if jitter is not None else os.environ.get("NEPSE_JITTER", 1.5))
        self.max_per_minute = int(max_per_minute if max_per_minute is not None
                                  else os.environ.get("NEPSE_MAX_PER_MINUTE", 25))
        self._lock = None            # created lazily inside the running event loop
        self._next = 0.0
        self._recent = []
        self.cooldown_until = 0.0
        self.failures = 0
        self.sent = 0
        self.waited = 0.0

    async def wait(self):
        import random

        if self._lock is None:
            self._lock = asyncio.Lock()
        async with self._lock:
            now = time.monotonic()
            self._recent = [t for t in self._recent if now - t < 60]
            delay = max(self._next - now, self.cooldown_until - now, 0.0)
            if len(self._recent) >= self.max_per_minute:
                delay = max(delay, self._recent[0] + 60 - now)
            if delay > 0:
                self.waited += delay
                await asyncio.sleep(delay)
            now = time.monotonic()
            self._recent.append(now)
            self.sent += 1
            self._next = now + self.min_gap + random.uniform(0, self.jitter)

    def success(self):
        self.failures = 0

    def penalize(self):
        import random

        self.failures += 1
        backoff = min(300.0, 5.0 * 2 ** (self.failures - 1)) * random.uniform(0.8, 1.2)
        self.cooldown_until = max(self.cooldown_until, time.monotonic() + backoff)
        return backoff

    def snapshot(self):
        now = time.monotonic()
        return {
            "min_gap_s": self.min_gap, "jitter_s": self.jitter, "max_per_minute": self.max_per_minute,
            "requests_sent": self.sent, "last_60s": sum(1 for t in self._recent if now - t < 60),
            "consecutive_failures": self.failures,
            "cooldown_remaining_s": round(max(0.0, self.cooldown_until - now), 1),
            "total_wait_s": round(self.waited, 1),
        }


MAX_RETRIES = 3   # per request, each after the limiter's growing cooldown


class NepseTokenExpired(Exception):
    pass


# =============================================================================
# Dummy ID managers  (was DummyIDUtils.py)
# =============================================================================
class _DummyIDManager:
    def __init__(self, market_status_function=None, date_function=datetime.now):
        self.data = None
        self.dummy_id = None
        self.date_stamp = None

        self.setDateFunction(date_function)
        self.setMarketStatusFunction(market_status_function)

    def setDateFunction(self, func):
        self.date_function = func

    def setMarketStatusFunction(self, func):
        self.market_status_function = func
        self.data = None

    def convertToDateTime(self, date_time_str):
        return datetime.strptime(date_time_str, "%Y-%m-%dT%H:%M:%S")

    def __repr__(self):
        return f"<Dummy ID: {self.dummy_id}, Date: {self.date_stamp}>"


class AsyncDummyIDManager(_DummyIDManager):
    def __init__(self, market_status_function=None, date_function=datetime.now):
        super().__init__(market_status_function, date_function)

        self.update_started = asyncio.Event()
        self.update_completed = asyncio.Event()

    async def populateData(self, force=False):
        today = self.date_function()

        # executes only if self.data is not initialized or force flag set to True is passed
        if self.data is None or force:
            if not self.update_started.is_set():
                self.update_started.set()
                self.update_completed.clear()
                try:   # never leave the flag set after a failed request
                    self.data = await self.market_status_function()
                    self.dummy_id = self.data["id"]
                    self.date_stamp = today
                finally:
                    self.update_completed.set()
                    self.update_started.clear()
                return
            await self.update_completed.wait()
            if self.data is None:      # the other coroutine's request failed
                raise NepseNetworkError()

        # check if day has already passed and another co-routine to update it is already started
        # if that's the case then just wait for that coroutine to complete itself.
        if self.date_stamp.date() < today.date():
            if self.update_started.is_set():
                await self.update_completed.wait()
            else:
                # set event
                self.update_started.set()
                self.update_completed.clear()
                try:   # never leave the flag set after a failed request
                    new_data = await self.market_status_function()

                    new_converted_date = self.convertToDateTime(new_data["asOf"])

                    # check if nepse date is equal to current date
                    if new_converted_date.date() == today.date():
                        self.data = new_data
                        self.dummy_id = self.data["id"]
                        self.date_stamp = new_converted_date

                    # nepse date is not equal to current date which means nepse is closed
                    # in such case we set the date stamp to today so that we dont have to check it everytime
                    else:
                        self.data = new_data
                        self.dummy_id = self.data["id"]
                        self.date_stamp = today
                finally:
                    self.update_completed.set()
                    self.update_started.clear()

    async def getDummyID(self):
        await self.populateData()
        return self.dummy_id


class DummyIDManager(_DummyIDManager):
    def __init__(self, market_status_function=None, date_function=datetime.now):
        super().__init__(market_status_function, date_function)

    def populateData(self, force=False):
        today = self.date_function()

        if self.data is None or force:
            self.data = self.market_status_function()
            self.dummy_id = self.data["id"]
            self.date_stamp = today
            return

        if self.date_stamp.date() < today.date():
            new_data = self.market_status_function()
            new_converted_date = self.convertToDateTime(new_data["asOf"])

            # check if nepse date is equal to current date
            if new_converted_date.date() == today.date():
                self.data = new_data
                self.dummy_id = self.data["id"]
                self.date_stamp = new_converted_date

            # nepse date is not equal to current date which means nepse is closed
            # in such case we set the date stamp to today so that we dont have to check it everytime
            else:
                self.data = new_data
                self.dummy_id = self.data["id"]
                self.date_stamp = today

    def getDummyID(self):
        self.populateData()
        return self.dummy_id


# =============================================================================
# Token managers + parser  (was TokenUtils.py)
# =============================================================================
class _TokenManager:
    def __init__(self, nepse):
        self.nepse = nepse

        self.MAX_UPDATE_PERIOD = 45

        self.token_parser = TokenParser()

        self.token_url = "/api/authenticate/prove"
        self.refresh_url = "/api/authenticate/refresh-token"

        self.access_token = None
        self.refresh_token = None
        self.token_time_stamp = None
        self.salts = None

    def isTokenValid(self):
        return (
            (int(time.time()) - self.token_time_stamp) < self.MAX_UPDATE_PERIOD
            if self.token_time_stamp
            else False
        )

    def __repr__(self):
        return (
            f"Access Token: {self.access_token}\nRefresh Token: {self.refresh_token}\nSalts: {self.salts}\nTimeStamp: {datetime.fromtimestamp(self.token_time_stamp).strftime('%Y-%m-%d %H:%M:%S')}"
            if self.access_token is not None
            else "Token Manager Not Initialized"
        )

    def _getValidTokenFromJSON(self, token_response):
        salts = []

        for salt_index in range(1, 6):
            val = int(token_response[f"salt{salt_index}"])
            salts.append(val)

        return (
            *self.token_parser.parse_token_response(token_response),
            int(token_response["serverTime"] / 1000),
            salts,
        )


class AsyncTokenManager(_TokenManager):
    def __init__(self, nepse):
        super().__init__(nepse)

        self.update_started = asyncio.Event()
        self.update_completed = asyncio.Event()

    async def getAccessToken(self):
        if self.isTokenValid():
            return self.access_token
        else:
            await self.update()
            return self.access_token

    async def getRefreshToken(self):
        if self.isTokenValid():
            return self.access_token
        else:
            await self.update()
            return self.refresh_token

    async def update(self):
        await self._setToken()

    async def _setToken(self):
        if not self.update_started.is_set():
            self.update_started.set()
            self.update_completed.clear()
            # finally: a failed token request must not leave update_started set,
            # or every later request would wait on update_completed forever.
            try:
                json_response = await self._getTokenHttpRequest()
                (
                    self.access_token,
                    self.refresh_token,
                    self.token_time_stamp,
                    self.salts,
                ) = self._getValidTokenFromJSON(json_response)
            finally:
                self.update_completed.set()
                self.update_started.clear()
        else:
            await self.update_completed.wait()

    async def _getTokenHttpRequest(self):
        return await self.nepse.requestGETAPI(
            url=self.token_url, include_authorization_headers=False
        )


class TokenManager(_TokenManager):
    def __init__(self, nepse):
        super().__init__(nepse)

    def getAccessToken(self):
        return (
            self.access_token
            if self.isTokenValid()
            else self.update() or self.access_token
        )

    def getRefreshToken(self):
        return (
            self.refresh_token
            if self.isTokenValid()
            else self.update() or self.refresh_token
        )

    def update(self):
        self._setToken()

    def _setToken(self):
        json_response = self._getTokenHttpRequest()

        (
            self.access_token,
            self.refresh_token,
            self.token_time_stamp,
            self.salts,
        ) = self._getValidTokenFromJSON(json_response)

    def _getTokenHttpRequest(self):
        return self.nepse.requestGETAPI(
            url=self.token_url, include_authorization_headers=False
        )


class TokenParser:
    def __init__(self):
        self.runtime = pywasm.core.Runtime()
        self.wasm_module = self.runtime.instance_from_file(
            f"{pathlib.Path(__file__).parent}/data/css.wasm"
        )

    def parse_token_response(self, token_response):
        n = self.runtime.invocate(
            self.wasm_module,
            "cdx",
            [
                token_response["salt1"],
                token_response["salt2"],
                token_response["salt3"],
                token_response["salt4"],
                token_response["salt5"],
            ],
        )[0]
        l = self.runtime.invocate(
            self.wasm_module,
            "rdx",
            [
                token_response["salt1"],
                token_response["salt2"],
                token_response["salt4"],
                token_response["salt3"],
                token_response["salt5"],
            ],
        )[0]
        o = self.runtime.invocate(
            self.wasm_module,
            "bdx",
            [
                token_response["salt1"],
                token_response["salt2"],
                token_response["salt4"],
                token_response["salt3"],
                token_response["salt5"],
            ],
        )[0]
        p = self.runtime.invocate(
            self.wasm_module,
            "ndx",
            [
                token_response["salt1"],
                token_response["salt2"],
                token_response["salt4"],
                token_response["salt3"],
                token_response["salt5"],
            ],
        )[0]
        q = self.runtime.invocate(
            self.wasm_module,
            "mdx",
            [
                token_response["salt1"],
                token_response["salt2"],
                token_response["salt4"],
                token_response["salt3"],
                token_response["salt5"],
            ],
        )[0]

        a = self.runtime.invocate(
            self.wasm_module,
            "cdx",
            [
                token_response["salt2"],
                token_response["salt1"],
                token_response["salt3"],
                token_response["salt5"],
                token_response["salt4"],
            ],
        )[0]
        b = self.runtime.invocate(
            self.wasm_module,
            "rdx",
            [
                token_response["salt2"],
                token_response["salt1"],
                token_response["salt3"],
                token_response["salt4"],
                token_response["salt5"],
            ],
        )[0]
        c = self.runtime.invocate(
            self.wasm_module,
            "bdx",
            [
                token_response["salt2"],
                token_response["salt1"],
                token_response["salt4"],
                token_response["salt3"],
                token_response["salt5"],
            ],
        )[0]
        d = self.runtime.invocate(
            self.wasm_module,
            "ndx",
            [
                token_response["salt2"],
                token_response["salt1"],
                token_response["salt4"],
                token_response["salt3"],
                token_response["salt5"],
            ],
        )[0]
        e = self.runtime.invocate(
            self.wasm_module,
            "mdx",
            [
                token_response["salt2"],
                token_response["salt1"],
                token_response["salt4"],
                token_response["salt3"],
                token_response["salt5"],
            ],
        )[0]

        access_token = token_response["accessToken"]
        refresh_token = token_response["refreshToken"]

        parsed_access_token = (
            access_token[0:n]
            + access_token[n + 1 : l]
            + access_token[l + 1 : o]
            + access_token[o + 1 : p]
            + access_token[p + 1 : q]
            + access_token[q + 1 :]
        )
        parsed_refresh_token = (
            refresh_token[0:a]
            + refresh_token[a + 1 : b]
            + refresh_token[b + 1 : c]
            + refresh_token[c + 1 : d]
            + refresh_token[d + 1 : e]
            + refresh_token[e + 1 :]
        )

        # returns both access_token and refresh_token, i don't know what's the purpose of refresh token.
        # Right now new access_token can be used for every new api request
        return (parsed_access_token, parsed_refresh_token)


# =============================================================================
# Nepse clients  (was NepseLib.py)
# =============================================================================
class _Nepse:
    def __init__(self, token_manager, dummy_id_manager):

        self.token_manager = token_manager(self)

        self.dummy_id_manager = dummy_id_manager(
            market_status_function=self.getMarketStatus,
            date_function=datetime.now,
        )
        # explicitly set value to True, can be disabled by user using setTLSVerification method
        self._tls_verify = True
        # list of all company that were listed in nepse (including delisted but doesn't include promoter shares)
        self.company_symbol_id_keymap = None
        # list of all valid company that are not delisted (includes promoter share)
        self.security_symbol_id_keymap = None

        self.company_list = None
        self.security_list = None

        self.sector_scrips = None

        self.floor_sheet_size = 500

        self.base_url = "https://www.nepalstock.com"

        self.load_json_api_end_points()
        self.load_json_dummy_data()
        self.load_json_header()

    ############################################### PRIVATE METHODS###############################################
    def getDummyID(self):
        return self.dummy_id_manager.getDummyID()

    def load_json_header(self):
        json_file_path = f"{pathlib.Path(__file__).parent}/data/HEADERS.json"
        with open(json_file_path, "r") as json_file:
            self.headers = json.load(json_file)
            self.headers["Host"] = self.base_url.replace("https://", "")
            self.headers["Referer"] = self.base_url.replace("https://", "")

    def load_json_api_end_points(self):
        json_file_path = f"{pathlib.Path(__file__).parent}/data/API_ENDPOINTS.json"
        with open(json_file_path, "r") as json_file:
            self.api_end_points = json.load(json_file)

    def get_full_url(self, api_url):
        return f"{self.base_url}{api_url}"

    def load_json_dummy_data(self):
        json_file_path = f"{pathlib.Path(__file__).parent}/data/DUMMY_DATA.json"
        with open(json_file_path, "r") as json_file:
            self.dummy_data = json.load(json_file)

    def getDummyData(self):
        return self.dummy_data

    def init_client(self, tls_verify):
        pass

    def requestGETAPI(self, url):
        pass

    def requestPOSTAPI(self, url, payload_generator):
        pass

    # These 3 functions maybe both sync/async which needs to be implemented by the the child class
    def getPOSTPayloadIDForScrips(self):
        pass

    def getPOSTPayloadID(self):
        pass

    def getPOSTPayloadIDForFloorSheet(self):
        pass

    def handle_response(self, response):
        match response.status_code:
            case status if 200 <= status < 300:
                # NEPSE returns 200 with an empty body when there is no data
                # (e.g. market depth while the market is closed).
                if not response.content:
                    return None
                return response.json()

            case 400:
                raise NepseInvalidClientRequest()

            case 401:  # access token expired
                raise NepseTokenExpired()

            case 502:
                raise NepseInvalidServerResponse()

            case 429 | 503:
                raise NepseRateLimited()

            case _:
                raise NepseNetworkError()

    ############################################### PUBLIC METHODS###############################################
    def setTLSVerification(self, flag):
        self._tls_verify = flag
        self.init_client(tls_verify=flag)

    # api requiring get method
    def getMarketStatus(self):
        return self.requestGETAPI(url=self.api_end_points["nepse_open_url"])

    def getPriceVolume(self):
        return self.requestGETAPI(url=self.api_end_points["price_volume_url"])

    def getSummary(self):
        return self.requestGETAPI(url=self.api_end_points["summary_url"])

    def getTopTenTradeScrips(self):
        return self.requestGETAPI(url=self.api_end_points["top_ten_trade_url"])

    def getTopTenTransactionScrips(self):
        return self.requestGETAPI(url=self.api_end_points["top_ten_transaction_url"])

    def getTopTenTurnoverScrips(self):
        return self.requestGETAPI(url=self.api_end_points["top_ten_turnover_url"])

    def getSupplyDemand(self):
        return self.requestGETAPI(url=self.api_end_points["supply_demand_url"])

    def getTopGainers(self):
        return self.requestGETAPI(url=self.api_end_points["top_gainers_url"])

    def getTopLosers(self):
        return self.requestGETAPI(url=self.api_end_points["top_losers_url"])

    def isNepseOpen(self):
        return self.requestGETAPI(url=self.api_end_points["nepse_open_url"])

    def getNepseIndex(self):
        return self.requestGETAPI(url=self.api_end_points["nepse_index_url"])

    def getNepseSubIndices(self):
        return self.requestGETAPI(url=self.api_end_points["nepse_subindices_url"])

    def getLiveMarket(self):
        return self.requestGETAPI(url=self.api_end_points["live-market"])

    def getNewsAlerts(self):
        return self.requestGETAPI(url=self.api_end_points["newsAlerts"])
    
    def getCorporateDisclosure(self):
        return self.requestGETAPI(url=self.api_end_points["corporateDisclosure"])

    def getPromoterShares(self):
        return self.requestGETAPI(url=self.api_end_points["promoter-shares"])
    
    def getClassification(self):
        return self.requestGETAPI(url=self.api_end_points["classification"])
    
    def getDebenture(self):
        url = f"{self.api_end_points['debentureAndBonds']}?type=debenture"
        return self.requestGETAPI(url=url)

    def getGovBonds(self):
        url = f"{self.api_end_points['debentureAndBonds']}?type=govBonds"
        return self.requestGETAPI(url=url)
    
    def getBroker(self):
        url = f"{self.api_end_points['broker-list']}?&size=null"
        return self.requestGETAPI(url=url)
    
    def getStockDealer(self):
        url = f"{self.api_end_points['stock-dealer-list']}?&size=null"
        return self.requestGETAPI(url=url)

    # api requiring post method
    def getPriceVolumeHistory(self, business_date=None):
        # NEPSE 400s on a literal "businessDate=None"; omit the param entirely
        # to get the latest business day instead.
        url = f"{self.api_end_points['todays_price']}?&size=500"
        if business_date:
            url += f"&businessDate={business_date}"
        return self.requestPOSTAPI(
            url=url, payload_generator=self.getPOSTPayloadIDForFloorSheet
        )

    def getDailyNepseIndexGraph(self):
        return self.requestPOSTAPI(
            url=self.api_end_points["nepse_index_daily_graph"],
            payload_generator=self.getPOSTPayloadID,
        )

    def getDailySensitiveIndexGraph(self):
        return self.requestPOSTAPI(
            url=self.api_end_points["sensitive_index_daily_graph"],
            payload_generator=self.getPOSTPayloadID,
        )

    def getDailyFloatIndexGraph(self):
        return self.requestPOSTAPI(
            url=self.api_end_points["float_index_daily_graph"],
            payload_generator=self.getPOSTPayloadID,
        )

    def getDailySensitiveFloatIndexGraph(self):
        return self.requestPOSTAPI(
            url=self.api_end_points["sensitive_float_index_daily_graph"],
            payload_generator=self.getPOSTPayloadID,
        )

    def getDailyBankSubindexGraph(self):
        return self.requestPOSTAPI(
            url=self.api_end_points["banking_sub_index_graph"],
            payload_generator=self.getPOSTPayloadID,
        )

    def getDailyDevelopmentBankSubindexGraph(self):
        return self.requestPOSTAPI(
            url=self.api_end_points["development_bank_sub_index_graph"],
            payload_generator=self.getPOSTPayloadID,
        )

    def getDailyFinanceSubindexGraph(self):
        return self.requestPOSTAPI(
            url=self.api_end_points["finance_sub_index_graph"],
            payload_generator=self.getPOSTPayloadID,
        )

    def getDailyHotelTourismSubindexGraph(self):
        return self.requestPOSTAPI(
            url=self.api_end_points["hotel_tourism_sub_index_graph"],
            payload_generator=self.getPOSTPayloadID,
        )

    def getDailyHydroSubindexGraph(self):
        return self.requestPOSTAPI(
            url=self.api_end_points["hydro_sub_index_graph"],
            payload_generator=self.getPOSTPayloadID,
        )

    def getDailyInvestmentSubindexGraph(self):
        return self.requestPOSTAPI(
            url=self.api_end_points["investment_sub_index_graph"],
            payload_generator=self.getPOSTPayloadID,
        )

    def getDailyLifeInsuranceSubindexGraph(self):
        return self.requestPOSTAPI(
            url=self.api_end_points["life_insurance_sub_index_graph"],
            payload_generator=self.getPOSTPayloadID,
        )

    def getDailyManufacturingSubindexGraph(self):
        return self.requestPOSTAPI(
            url=self.api_end_points["manufacturing_sub_index_graph"],
            payload_generator=self.getPOSTPayloadID,
        )

    def getDailyMicrofinanceSubindexGraph(self):
        return self.requestPOSTAPI(
            url=self.api_end_points["microfinance_sub_index_graph"],
            payload_generator=self.getPOSTPayloadID,
        )

    def getDailyMutualfundSubindexGraph(self):
        return self.requestPOSTAPI(
            url=self.api_end_points["mutual_fund_sub_index_graph"],
            payload_generator=self.getPOSTPayloadID,
        )

    def getDailyNonLifeInsuranceSubindexGraph(self):
        return self.requestPOSTAPI(
            url=self.api_end_points["non_life_insurance_sub_index_graph"],
            payload_generator=self.getPOSTPayloadID,
        )

    def getDailyOthersSubindexGraph(self):
        return self.requestPOSTAPI(
            url=self.api_end_points["others_sub_index_graph"],
            payload_generator=self.getPOSTPayloadID,
        )

    def getDailyTradingSubindexGraph(self):
        return self.requestPOSTAPI(
            url=self.api_end_points["trading_sub_index_graph"],
            payload_generator=self.getPOSTPayloadID,
        )


class AsyncNepse(_Nepse):
    def __init__(self):
        super().__init__(AsyncTokenManager, AsyncDummyIDManager)
        # internal flag to set tls verification true or false during http request
        self.init_client(tls_verify=self._tls_verify)

    ############################################### PRIVATE METHODS###############################################
    async def getPOSTPayloadIDForScrips(self):
        dummy_id = await self.getDummyID()
        e = self.getDummyData()[dummy_id] + dummy_id + 2 * (date.today().day)
        return e

    async def getPOSTPayloadID(self):
        e = await self.getPOSTPayloadIDForScrips()
        # we need to await before update is completed
        await self.token_manager.update_completed.wait()
        post_payload_id = (
            e
            + self.token_manager.salts[3 if e % 10 < 5 else 1] * date.today().day
            - self.token_manager.salts[(3 if e % 10 < 5 else 1) - 1]
        )
        return post_payload_id

    async def getPOSTPayloadIDForFloorSheet(self):
        e = await self.getPOSTPayloadIDForScrips()

        # we need to await before update is completed
        await self.token_manager.update_completed.wait()

        post_payload_id = (
            e
            + self.token_manager.salts[1 if e % 10 < 4 else 3] * date.today().day
            - self.token_manager.salts[(1 if e % 10 < 4 else 3) - 1]
        )
        return post_payload_id

    async def getAuthorizationHeaders(self):
        headers = self.headers
        access_token = await self.token_manager.getAccessToken()

        headers = {
            "Authorization": f"Salter {access_token}",
            "Content-Type": "application/json",
            **self.headers,
        }

        return headers

    def init_client(self, tls_verify):
        self.client = httpx.AsyncClient(verify=tls_verify, http2=False, timeout=60)

    # Errors worth another try after a cooldown (the old code retried connection
    # errors immediately and forever, which hammers the site when it is struggling).
    _RETRYABLE = (httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError,
                  httpx.TimeoutException, NepseRateLimited, NepseInvalidServerResponse)

    @property
    def rate_limiter(self):
        if getattr(self, "_rate_limiter", None) is None:
            self._rate_limiter = RateLimiter()
        return self._rate_limiter

    async def _send(self, method, url, build):
        """One paced request with bounded retries. ``build`` returns the kwargs
        (headers / body); it runs BEFORE the limiter so a token refresh or dummy-id
        lookup takes its own slot instead of firing back-to-back with this one."""
        for attempt in range(MAX_RETRIES + 1):
            kwargs = await build()
            await self.rate_limiter.wait()
            try:
                response = await self.client.request(method, self.get_full_url(api_url=url), **kwargs)
                result = self.handle_response(response)
                self.rate_limiter.success()
                return result
            except self._RETRYABLE as exc:
                self.rate_limiter.penalize()
                if attempt >= MAX_RETRIES:
                    if isinstance(exc, (NepseRateLimited, NepseInvalidServerResponse)):
                        raise
                    raise NepseNetworkError() from exc
            except NepseTokenExpired:
                if attempt >= MAX_RETRIES:
                    raise
                await self.token_manager.update()

    async def requestGETAPI(self, url, include_authorization_headers=True):
        async def build():
            return {"headers": (await self.getAuthorizationHeaders()
                                if include_authorization_headers else self.headers)}
        return await self._send("GET", url, build)

    async def requestPOSTAPI(self, url, payload_generator):
        async def build():
            return {"headers": await self.getAuthorizationHeaders(),
                    "content": json.dumps({"id": await payload_generator()})}
        return await self._send("POST", url, build)

    ############################################### PUBLIC METHODS###############################################
    # api requiring get method
    async def getCompanyList(self):
        self.company_list = await self.requestGETAPI(
            url=self.api_end_points["company_list_url"]
        )
        # return a copy of self.company_list so than changes after return are not perisistent
        return list(self.company_list)

    async def getSecurityList(self):
        self.security_list = await self.requestGETAPI(
            url=self.api_end_points["security_list_url"]
        )
        # return a copy of self.company_list so than changes after return are not perisistent
        return list(self.security_list)

    async def getSectorScrips(self):
        if self.sector_scrips is None:
            company_info_dict = {
                company_info["symbol"]: company_info
                for company_info in (await self.getCompanyList())
            }
            sector_scrips = defaultdict(list)

            for security_info in await self.getSecurityList():
                symbol = security_info["symbol"]
                if company_info_dict.get(symbol):
                    company_info = company_info_dict[symbol]
                    sector_name = company_info["sectorName"]
                    sector_scrips[sector_name].append(symbol)
                else:
                    sector_scrips["Promoter Share"].append(symbol)

            self.sector_scrips = dict(sector_scrips)
        # return a copy of self.sector_scrips so than changes after return are not perisistent
        return dict(self.sector_scrips)

    async def getCompanyIDKeyMap(self, force_update=False):
        if self.company_symbol_id_keymap is None or force_update:
            company_list = await self.getCompanyList()
            self.company_symbol_id_keymap = {
                company["symbol"]: company["id"] for company in company_list
            }
        return self.company_symbol_id_keymap

    async def getSecurityIDKeyMap(self, force_update=False):
        if self.security_symbol_id_keymap is None or force_update:
            security_list = await self.getSecurityList()
            self.security_symbol_id_keymap = {
                security["symbol"]: security["id"] for security in security_list
            }
        return self.security_symbol_id_keymap

    async def getCompanyPriceVolumeHistory(
        self, symbol, start_date=None, end_date=None
    ):
        end_date = end_date if end_date else date.today()
        start_date = start_date if start_date else (end_date - timedelta(days=365))
        symbol = symbol.upper()
        company_id = (await self.getSecurityIDKeyMap())[symbol]
        url = f"{self.api_end_points['company_price_volume_history']}{company_id}?&size=500&startDate={start_date}&endDate={end_date}"
        return (await self.requestGETAPI(url=url))["content"]

    # api requiring post method
    async def getDailyScripPriceGraph(self, symbol):
        symbol = symbol.upper()
        company_id = (await self.getSecurityIDKeyMap())[symbol]
        return await self.requestPOSTAPI(
            url=f"{self.api_end_points['company_daily_graph']}{company_id}",
            payload_generator=self.getPOSTPayloadIDForScrips,
        )

    async def getCompanyDetails(self, symbol):
        symbol = symbol.upper()
        company_id = (await self.getSecurityIDKeyMap())[symbol]
        return await self.requestPOSTAPI(
            url=f"{self.api_end_points['company_details']}{company_id}",
            payload_generator=self.getPOSTPayloadIDForScrips,
        )

    async def getCompanyProfiles(self, symbol):
        symbol = symbol.upper()
        company_id = (await self.getSecurityIDKeyMap())[symbol]
        # NOTE: unlike getCompanyDetails (/security/{id}, which is a POST),
        # the profile endpoint (/security/profile/{id}) only accepts GET.
        return await self.requestGETAPI(
            url=f"{self.api_end_points['company_profile']}/{company_id}",
        )
    async def getBoardOfDirectors(self, symbol):
        symbol = symbol.upper()
        company_id = (await self.getSecurityIDKeyMap())[symbol]
        # NOTE: unlike getCompanyDetails (/security/{id}, which is a POST),
        # the board of directors endpoint (/security/boardOfDirectors/{id}) only accepts GET.
        return await self.requestGETAPI(
            url=f"{self.api_end_points['board_of_directors']}/{company_id}",
        )

    async def getImage(self, file_location):
        # The getImage endpoint returns {"content": "<base64-encoded image>"}.
        # file_location may contain spaces / special chars, so URL-encode it.
        encoded = quote(file_location, safe="")
        return await self.requestGETAPI(
            url=f"{self.api_end_points['security_image']}?fileLocation={encoded}"
        )

    async def getCompanyLogo(self, symbol):
        """Return (raw_image_bytes, file_location) for a company's logo.

        Returns (None, None) if the company has no logo on file.
        """
        profile = await self.getCompanyProfiles(symbol)
        file_location = profile.get("logoFilePath")
        if not file_location:
            return None, None
        result = await self.getImage(file_location)
        content = result.get("content") if result else None
        if not content:
            return None, file_location
        # NEPSE strips the trailing '=' padding from the base64 string.
        content += "=" * (-len(content) % 4)
        return base64.b64decode(content), file_location
    
    async def getBoardOfDirectorsImage(self, file_location):
        """Return (raw_image_bytes, file_location) for a board-of-directors member photo.

        `file_location` is a director's `memberPhotoPath`, as returned by
        getBoardOfDirectors(). The photo is served by the same /security/getImage
        endpoint as company logos.

        Returns (None, file_location) if the photo cannot be fetched.
        """
        if not file_location:
            return None, None
        result = await self.getImage(file_location)
        content = result.get("content") if result else None
        if not content:
            return None, file_location
        # NEPSE strips the trailing '=' padding from the base64 string.
        content += "=" * (-len(content) % 4)
        return base64.b64decode(content), file_location
    
    async def getCorporateActions(self, symbol):
        symbol = symbol.upper()
        company_id = (await self.getSecurityIDKeyMap())[symbol]

        return await self.requestGETAPI(
            url=f"{self.api_end_points['corporate_actions']}/{company_id}",
        )
    async def getFinancials(self, symbol):
        """List a company's filed financial reports.

        GET /api/nots/application/reports/{id}. Each report carries an
        `applicationDocumentDetailsList[].encryptedId` that getReportFile() turns
        into the actual PDF. (Like corporate-actions, this is GET + '/{id}'; POST
        or a missing slash both get a 400/404 from NEPSE.)
        """
        symbol = symbol.upper()
        company_id = (await self.getSecurityIDKeyMap())[symbol]
        return await self.requestGETAPI(
            url=f"{self.api_end_points['financials']}/{company_id}",
        )

    async def getReportFile(self, encrypted_id):
        """Return (file_bytes, content_type) for a report document, or (None, None).

        GET /api/nots/application/fetchFiles?encryptedId=... streams the raw PDF
        (not JSON), so this bypasses requestGETAPI's .json() handling. The
        `encrypted_id` is the full 128-char value from getAGM(); a
        truncated id yields a 500 from NEPSE.
        """
        url = (
            f"{self.api_end_points['fetch_files']}"
            f"?encryptedId={quote(encrypted_id, safe='')}"
        )
        response = await self.client.get(
            self.get_full_url(api_url=url),
            headers=await self.getAuthorizationHeaders(),
        )
        if response.status_code == 401:  # token expired -> refresh once and retry
            await self.token_manager.update()
            response = await self.client.get(
                self.get_full_url(api_url=url),
                headers=await self.getAuthorizationHeaders(),
            )
        if response.status_code >= 400 or not response.content:
            return None, None
        return response.content, response.headers.get("content-type", "application/pdf")
    
    async def getAgm(self, symbol):
        """List a company's filed AGM reports.

        GET /api/nots/application/agm/{id}. Each report carries an
        `applicationDocumentDetailsList[].encryptedId` that getReportFile() turns
        into the actual PDF. (Like corporate-actions, this is GET + '/{id}'; POST
        or a missing slash both get a 400/404 from NEPSE.)
        """
        symbol = symbol.upper()
        company_id = (await self.getSecurityIDKeyMap())[symbol]
        return await self.requestGETAPI(
            url=f"{self.api_end_points['agm']}/{company_id}",
        )
    
    async def getFloorSheet(self, show_progress=False):

        url = f"{self.api_end_points['floor_sheet']}?&size={self.floor_sheet_size}&sort=contractId,desc"
        # NEPSE intermittently serves an empty page; retry so the first page
        # (which also carries totalPages) is not lost.
        sheet = None
        for _ in range(3):
            sheet = await self.requestPOSTAPI(
                url=url, payload_generator=self.getPOSTPayloadIDForFloorSheet
            )
            if sheet and sheet["floorsheets"]["content"]:
                break
        if not sheet:
            return []
        floor_sheets = sheet["floorsheets"]["content"]
        max_page = sheet["floorsheets"]["totalPages"]

        # page 0 is already downloaded so starting from 1. Pages are fetched one
        # after another (paced by the rate limiter), not all at once: firing ~70
        # requests in parallel is exactly what gets a client blocked.
        page_range = range(1, max_page)
        if show_progress:
            page_range = tqdm.tqdm(page_range)
        for page_number in page_range:
            floor_sheets.extend(await self._getFloorSheetPageNumber(url, page_number))
        return floor_sheets

    async def _getFloorSheetPageNumber(self, url, page_number):
        # NEPSE intermittently serves an empty page under concurrent load;
        # retry so rows aren't silently dropped from the merged sheet.
        for _ in range(3):
            current_sheet = await self.requestPOSTAPI(
                url=f"{url}&page={page_number}",
                payload_generator=self.getPOSTPayloadIDForFloorSheet,
            )
            current_sheet_content = (
                current_sheet["floorsheets"]["content"] if current_sheet else []
            )
            if current_sheet_content:
                return current_sheet_content
        return []

    async def getFloorSheetOf(self, symbol, business_date=None):
        # business date can be YYYY-mm-dd string or date object
        symbol = symbol.upper()
        company_id = (await self.getSecurityIDKeyMap())[symbol]
        business_date = (
            date.fromisoformat(f"{business_date}") if business_date else date.today()
        )
        # NEPSE's nginx now 403s the dedicated /security/floorsheet/{id} path,
        # so filter the market-wide floorsheet by stockId instead. That endpoint
        # only serves the current trading day (businessDate is ignored upstream),
        # hence the per-row date filter below: other dates return [].
        url = f"{self.api_end_points['floor_sheet']}?&stockId={company_id}&businessDate={business_date}&size={self.floor_sheet_size}&sort=contractId,desc"
        # NEPSE returns an empty first page while its stockId filter cache is
        # cold (and intermittently under load); retry before giving up.
        sheet = None
        for _ in range(3):
            sheet = await self.requestPOSTAPI(
                url=url, payload_generator=self.getPOSTPayloadIDForFloorSheet
            )
            if sheet and sheet["floorsheets"]["content"]:
                break
        if sheet:  # sheet might be empty
            floor_sheets = sheet["floorsheets"]["content"]
            for page in range(1, sheet["floorsheets"]["totalPages"]):
                floor_sheets.extend(await self._getFloorSheetPageNumber(url, page))
        else:
            floor_sheets = []
        return [
            row for row in floor_sheets if row.get("businessDate") == str(business_date)
        ]

    async def getSymbolMarketDepth(self, symbol):
        symbol = symbol.upper()
        company_id = await self.getSecurityIDKeyMap()
        url = f"{self.api_end_points['market-depth']}{company_id[symbol]}/"
        result = await self.requestGETAPI(url=url)
        return result


class Nepse(_Nepse):
    def __init__(self):
        super().__init__(TokenManager, DummyIDManager)
        # internal flag to set tls verification true or false during http request
        self.init_client(tls_verify=self._tls_verify)

    ############################################### PRIVATE METHODS###############################################
    def getPOSTPayloadIDForScrips(self):
        dummy_id = self.getDummyID()
        e = self.getDummyData()[dummy_id] + dummy_id + 2 * (date.today().day)
        return e

    def getPOSTPayloadID(self):
        e = self.getPOSTPayloadIDForScrips()
        post_payload_id = (
            e
            + self.token_manager.salts[3 if e % 10 < 5 else 1] * date.today().day
            - self.token_manager.salts[(3 if e % 10 < 5 else 1) - 1]
        )
        return post_payload_id

    def getPOSTPayloadIDForFloorSheet(self):
        e = self.getPOSTPayloadIDForScrips()
        post_payload_id = (
            e
            + self.token_manager.salts[1 if e % 10 < 4 else 3] * date.today().day
            - self.token_manager.salts[(1 if e % 10 < 4 else 3) - 1]
        )
        return post_payload_id

    def getAuthorizationHeaders(self):
        headers = self.headers
        access_token = self.token_manager.getAccessToken()

        headers = {
            "Authorization": f"Salter {access_token}",
            "Content-Type": "application/json",
            **self.headers,
        }

        return headers

    def init_client(self, tls_verify):
        self.client = httpx.Client(verify=tls_verify, http2=True, timeout=100)

    def requestGETAPI(self, url, include_authorization_headers=True):
        try:
            response = self.client.get(
                self.get_full_url(api_url=url),
                headers=(
                    self.getAuthorizationHeaders()
                    if include_authorization_headers
                    else self.headers
                ),
            )
            return self.handle_response(response)
        except (httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError):
            return self.requestGETAPI(url, include_authorization_headers)
        except NepseTokenExpired:
            self.token_manager.update()
            return self.requestGETAPI(url)

    def requestPOSTAPI(self, url, payload_generator):
        try:
            response = self.client.post(
                self.get_full_url(api_url=url),
                headers=self.getAuthorizationHeaders(),
                data=json.dumps({"id": payload_generator()}),
            )
            return self.handle_response(response)
        except (httpx.RemoteProtocolError, httpx.ReadError, httpx.ConnectError):
            return self.requestPOSTAPI(url, payload_generator)
        except NepseTokenExpired:
            self.token_manager.update()
            return self.requestPOSTAPI(url, payload_generator)

    ############################################### PUBLIC METHODS###############################################
    # api requiring get method
    def getCompanyList(self):
        self.company_list = self.requestGETAPI(
            url=self.api_end_points["company_list_url"]
        )
        # return a copy of self.company_list so than changes after return are not perisistent
        return list(self.company_list)

    def getSecurityList(self):
        self.security_list = self.requestGETAPI(
            url=self.api_end_points["security_list_url"]
        )
        # return a copy of self.company_list so than changes after return are not perisistent
        return list(self.security_list)

    def getSectorScrips(self):
        if self.sector_scrips is None:
            company_info_dict = {
                company_info["symbol"]: company_info
                for company_info in self.getCompanyList()
            }
            sector_scrips = defaultdict(list)

            for security_info in self.getSecurityList():
                symbol = security_info["symbol"]
                if company_info_dict.get(symbol):
                    company_info = company_info_dict[symbol]
                    sector_name = company_info["sectorName"]
                    sector_scrips[sector_name].append(symbol)
                else:
                    sector_scrips["Promoter Share"].append(symbol)

            self.sector_scrips = dict(sector_scrips)
        # return a copy of self.sector_scrips so than changes after return are not perisistent
        return dict(self.sector_scrips)

    def getCompanyIDKeyMap(self, force_update=False):
        if self.company_symbol_id_keymap is None or force_update:
            company_list = self.getCompanyList()
            self.company_symbol_id_keymap = {
                company["symbol"]: company["id"] for company in company_list
            }
        return self.company_symbol_id_keymap

    def getSecurityIDKeyMap(self, force_update=False):
        if self.security_symbol_id_keymap is None or force_update:
            security_list = self.getSecurityList()
            self.security_symbol_id_keymap = {
                security["symbol"]: security["id"] for security in security_list
            }
        return self.security_symbol_id_keymap

    def getCompanyPriceVolumeHistory(self, symbol, start_date=None, end_date=None):
        end_date = end_date if end_date else date.today()
        start_date = start_date if start_date else (end_date - timedelta(days=365))
        symbol = symbol.upper()
        company_id = self.getSecurityIDKeyMap()[symbol]
        url = f"{self.api_end_points['company_price_volume_history']}{company_id}?&size=500&startDate={start_date}&endDate={end_date}"
        return self.requestGETAPI(url=url)

    # api requiring post method
    def getDailyScripPriceGraph(self, symbol):
        symbol = symbol.upper()
        company_id = self.getSecurityIDKeyMap()[symbol]
        return self.requestPOSTAPI(
            url=f"{self.api_end_points['company_daily_graph']}{company_id}",
            payload_generator=self.getPOSTPayloadIDForScrips,
        )

    def getCompanyDetails(self, symbol):
        symbol = symbol.upper()
        company_id = self.getSecurityIDKeyMap()[symbol]
        return self.requestPOSTAPI(
            url=f"{self.api_end_points['company_details']}{company_id}",
            payload_generator=self.getPOSTPayloadIDForScrips,
        )
    def getCompanyProfiles(self, symbol):
        symbol = symbol.upper()
        company_id = self.getSecurityIDKeyMap()[symbol]
        # NOTE: unlike getCompanyDetails (/security/{id}, which is a POST),
        # the profile endpoint (/security/profile/{id}) only accepts GET.
        return self.requestGETAPI(
            url=f"{self.api_end_points['company_profile']}/{company_id}",
        )
    def getBoardOfDirectors(self, symbol):
        symbol = symbol.upper()
        company_id = self.getSecurityIDKeyMap()[symbol]
        # NOTE: unlike getCompanyDetails (/security/{id}, which is a POST),
        # the board of directors endpoint (/security/boardOfDirectors/{id}) only accepts GET.
        return self.requestGETAPI(
            url=f"{self.api_end_points['board_of_directors']}/{company_id}",
        )
          

    def _getFloorSheetPageNumber(self, url, page_number):
        # NEPSE intermittently serves an empty page; retry so rows aren't
        # silently dropped from the merged sheet.
        for _ in range(3):
            current_sheet = self.requestPOSTAPI(
                url=f"{url}&page={page_number}",
                payload_generator=self.getPOSTPayloadIDForFloorSheet,
            )
            current_sheet_content = (
                current_sheet["floorsheets"]["content"] if current_sheet else []
            )
            if current_sheet_content:
                return current_sheet_content
        return []

    def getFloorSheet(self, show_progress=False):
        url = f"{self.api_end_points['floor_sheet']}?&size={self.floor_sheet_size}&sort=contractId,desc"
        # NEPSE intermittently serves an empty page; retry so the first page
        # (which also carries totalPages) is not lost.
        sheet = None
        for _ in range(3):
            sheet = self.requestPOSTAPI(
                url=url, payload_generator=self.getPOSTPayloadIDForFloorSheet
            )
            if sheet and sheet["floorsheets"]["content"]:
                break
        if not sheet:
            return []
        floor_sheets = sheet["floorsheets"]["content"]
        max_page = sheet["floorsheets"]["totalPages"]
        page_range = (
            tqdm.tqdm(range(1, max_page)) if show_progress else range(1, max_page)
        )
        for page_number in page_range:
            floor_sheets.extend(self._getFloorSheetPageNumber(url, page_number))
        return floor_sheets

    def getFloorSheetOf(self, symbol, business_date=None):
        # business date can be YYYY-mm-dd string or date object
        symbol = symbol.upper()
        company_id = self.getSecurityIDKeyMap()[symbol]
        business_date = (
            date.fromisoformat(f"{business_date}") if business_date else date.today()
        )
        # NEPSE's nginx now 403s the dedicated /security/floorsheet/{id} path,
        # so filter the market-wide floorsheet by stockId instead. That endpoint
        # only serves the current trading day (businessDate is ignored upstream),
        # hence the per-row date filter below: other dates return [].
        url = f"{self.api_end_points['floor_sheet']}?&stockId={company_id}&businessDate={business_date}&size={self.floor_sheet_size}&sort=contractId,desc"
        # NEPSE returns an empty first page while its stockId filter cache is
        # cold (and intermittently under load); retry before giving up.
        sheet = None
        for _ in range(3):
            sheet = self.requestPOSTAPI(
                url=url, payload_generator=self.getPOSTPayloadIDForFloorSheet
            )
            if sheet and sheet["floorsheets"]["content"]:
                break
        if sheet:  # sheet might be empty
            floor_sheets = sheet["floorsheets"]["content"]
            for page in range(1, sheet["floorsheets"]["totalPages"]):
                floor_sheets.extend(self._getFloorSheetPageNumber(url, page))
        else:
            floor_sheets = []
        return [
            row for row in floor_sheets if row.get("businessDate") == str(business_date)
        ]

    def getSymbolMarketDepth(self, symbol):
        symbol = symbol.upper()
        company_id = self.getSecurityIDKeyMap()[symbol]
        url = f"{self.api_end_points['market-depth']}{company_id}/"
        return self.requestGETAPI(url=url)
