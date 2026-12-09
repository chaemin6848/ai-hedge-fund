"""NH투자증권 (Namuh / N2 PLUG Open API) — read-only account access.

What the fund can do with an NH account: list its accounts, read the
domestic (krstock) and overseas (gbstock) balances, and hand the analysts
your real US holdings to review. What it cannot do: trade. The client
below refuses any path outside READ_PATHS before a request is built, so no
order endpoint is reachable from this module, by design.

Protocol (from NH's own SDK and OpenAPI specs, github.com/PLUG-OpenAPI):

    token   POST {auth}/oauth2/token?appkey=..&appsecretkey=..&grant_type=client_credentials&scope=oob
            24 hours; every reissue sends the owner a security alert, so the
            token is cached on disk and reissued only when expired or on 401
    call    POST {base}{path}, JSON {"Input_0": {...}}, "authorization: Bearer <token>"
            HTTP 200 is not success by itself: rsp_cd / rsp_msg carry the
            business answer, and an answer without the expected Output is raised
    limit   about 5 calls a second; this client keeps to 4

Configuration — the same variables NH's SDK and MCP server read, so an
existing setup works unchanged (environment or ~/.hedge-fund/.env):

    NHPLUG_APP_KEY / NHPLUG_APP_SECRET    issued at nhplug.com (Namuh) or n2plug.com (N2)
    NHPLUG_BASE_URL     default https://api.nhplug.com:8443 (moapi.* for mock trading)
    NHPLUG_AUTH_URL     default https://api.nhplug.com:8443 (tokens come from api.* only)
    NHPLUG_DEFAULT_ACCOUNT   the account to read when none is named
"""

from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from collections import deque
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

import requests

from hedge_fund.paths import CACHE_DIR, write_atomic

ALLOWED_HOSTS = ("api.nhplug.com", "moapi.nhplug.com", "api.n2plug.com", "moapi.n2plug.com")
DEFAULT_URL = "https://api.nhplug.com:8443"

ACCOUNTS_PATH = "/n2/acctinfo"
KR_BALANCE_PATH = "/krstock/inquiry/v1/balance"
US_BALANCE_PATH = "/gbstock/inquiry/v1/balance"
# The only paths this module will ever call. Orders live elsewhere and stay unreachable.
READ_PATHS = frozenset({ACCOUNTS_PATH, KR_BALANCE_PATH, US_BALANCE_PATH})

ACCOUNT_TYPES = {"01": ("live", "운영(일반)"), "02": ("live", "운영(주문대리인)"), "03": ("mock", "모의투자")}

# Overseas markets (fc_sec_trd_nat_cd) as NH codes them.
MARKETS = {"us": "200", "jp": "070", "hk": "120", "sh": "160", "sz": "170"}
CURRENCIES = {"us": "USD", "jp": "JPY", "hk": "HKD", "sh": "CNY", "sz": "CNY"}


class NHError(RuntimeError):
    """NH refused, failed, or answered something this client cannot read."""


def _host(url: str) -> str:
    return url.split("://", 1)[-1].split("/", 1)[0].split(":", 1)[0].lower()


def _brand(url: str) -> str:
    return _host(url).split(".", 1)[-1]


def _checked_url(url: str, name: str) -> str:
    """Credentials only ever go to NH's own hosts, over https."""
    url = (url or "").strip().rstrip("/")
    if not url.lower().startswith("https://"):
        raise NHError(f"{name} must be https: {url!r}")
    if "/" in url.split("://", 1)[1]:
        raise NHError(f"{name} must be a host without a path, e.g. {DEFAULT_URL}")
    if _host(url) not in ALLOWED_HOSTS:
        raise NHError(f"{name} host {_host(url)!r} is not an NH PLUG host ({', '.join(ALLOWED_HOSTS)})")
    return url


def _number(value) -> float:
    """NH sends numbers as strings, sometimes padded or with commas; blank is zero."""
    if value is None:
        return 0.0
    text = str(value).strip().replace(",", "")
    if not text:
        return 0.0
    try:
        return float(text)
    except ValueError as exc:
        raise NHError(f"not a number: {value!r}") from exc


class NHPlugClient:
    """A read-only NH PLUG REST client: token cache, throttle, path allowlist."""

    def __init__(
        self,
        app_key: str | None = None,
        app_secret: str | None = None,
        *,
        base_url: str | None = None,
        auth_url: str | None = None,
        token_dir: Path | None = None,
        session: requests.Session | None = None,
        rate_per_second: float = 4.0,
        clock: Callable[[], float] = time.time,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._key = app_key or os.environ.get("NHPLUG_APP_KEY") or os.environ.get("APP_KEY")
        self._secret = app_secret or os.environ.get("NHPLUG_APP_SECRET") or os.environ.get("APP_SECRET")
        if not self._key or not self._secret:
            raise NHError("NH PLUG: set NHPLUG_APP_KEY and NHPLUG_APP_SECRET (issued at nhplug.com or "
                          "n2plug.com) in your shell or in ~/.hedge-fund/.env")
        self.base_url = _checked_url(base_url or os.environ.get("NHPLUG_BASE_URL") or DEFAULT_URL,
                                     "NHPLUG_BASE_URL")
        self.auth_url = _checked_url(auth_url or os.environ.get("NHPLUG_AUTH_URL") or DEFAULT_URL,
                                     "NHPLUG_AUTH_URL")
        if _brand(self.base_url) != _brand(self.auth_url):
            raise NHError(f"NHPLUG_BASE_URL ({_host(self.base_url)}) and NHPLUG_AUTH_URL "
                          f"({_host(self.auth_url)}) are different brands (Namuh vs N2); use one")
        self._http = session or requests.Session()
        self._rate = rate_per_second
        self._clock = clock
        self._sleep = sleep
        self._calls: deque[float] = deque()
        self._lock = threading.Lock()
        scope = hashlib.sha256(f"{self._key}|{self.auth_url}".encode()).hexdigest()[:12]
        self._token_path = (token_dir or CACHE_DIR) / f"nh-token-{scope}.json"
        self._token: str | None = None
        self._expires = 0.0

    @property
    def environment(self) -> str:
        """"mock" against moapi.*, else "live"."""
        return "mock" if _host(self.base_url).startswith("moapi.") else "live"

    def call(self, path: str, input_0: dict | None = None) -> dict:
        if path not in READ_PATHS:
            raise NHError(f"{path}: this client is read-only and only calls {', '.join(sorted(READ_PATHS))}")
        body = json.dumps({"Input_0": input_0 or {}})
        for attempt in range(2):
            self._throttle()
            headers = {"authorization": f"Bearer {self._token_now(force=attempt > 0)}",
                       "content-type": "application/json; charset=UTF-8"}
            try:
                response = self._http.post(f"{self.base_url}{path}", headers=headers, data=body, timeout=15)
            except requests.RequestException as exc:
                raise NHError(f"NH {path}: {type(exc).__name__}: {exc}") from exc
            if attempt == 0 and (response.status_code == 401 or "IGW40043" in response.text):
                self._forget_token()
                continue
            break
        if response.status_code == 429:
            raise NHError(f"NH {path}: rate limited (HTTP 429); wait a second and try again")
        try:
            data = response.json()
        except ValueError as exc:
            raise NHError(f"NH {path}: HTTP {response.status_code}, not JSON: {response.text[:200]}") from exc
        if not isinstance(data, dict):
            raise NHError(f"NH {path}: unexpected answer {data!r}")
        if response.status_code >= 400:
            message = data.get("rsp_msg") or data.get("error_description") or data.get("error") or data
            raise NHError(f"NH {path}: HTTP {response.status_code}: {message}")
        return data

    # -- token ------------------------------------------------------------

    def _token_now(self, *, force: bool = False) -> str:
        now = self._clock()
        if not force and self._token and self._expires > now + 60:
            return self._token
        if not force:
            try:
                cached = json.loads(self._token_path.read_text())
                if cached.get("token") and float(cached.get("exp", 0)) > now + 60:
                    self._token, self._expires = cached["token"], float(cached["exp"])
                    return self._token
            except (OSError, ValueError):
                pass
        try:
            response = self._http.post(
                f"{self.auth_url}/oauth2/token",
                params={"appkey": self._key, "appsecretkey": self._secret,
                        "grant_type": "client_credentials", "scope": "oob"},
                headers={"content-type": "application/x-www-form-urlencoded"}, timeout=15)
        except requests.RequestException as exc:
            raise NHError(f"NH token: {type(exc).__name__}: {exc}") from exc
        try:
            data = response.json()
        except ValueError:
            data = {}
        token = data.get("access_token") if response.status_code == 200 and isinstance(data, dict) else None
        if not token:
            reason = (data.get("error_description") or data.get("rsp_msg")) if isinstance(data, dict) else None
            raise NHError(f"NH token: HTTP {response.status_code}: {reason or response.text[:200]} "
                          "(check the app key and secret)")
        self._token, self._expires = token, now + float(data.get("expires_in", 86400))
        try:
            self._token_path.parent.mkdir(parents=True, exist_ok=True)
            write_atomic(self._token_path, json.dumps({"token": self._token, "exp": self._expires}))
            os.chmod(self._token_path, 0o600)
        except OSError:
            pass  # a token that cannot be cached still works for this process
        return token

    def _forget_token(self) -> None:
        self._token, self._expires = None, 0.0
        try:
            self._token_path.unlink(missing_ok=True)
        except OSError:
            pass

    def _throttle(self) -> None:
        if self._rate <= 0:
            return
        while True:
            with self._lock:
                now = time.monotonic()
                while self._calls and now - self._calls[0] >= 1.0:
                    self._calls.popleft()
                if len(self._calls) < self._rate:
                    self._calls.append(now)
                    return
                wait = 1.0 - (now - self._calls[0])
            self._sleep(max(wait, 0.001))


# ---------------------------------------------------------------------------
# What the fund reads
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class NHAccount:
    number: str
    type: str
    environment: str   # live | mock | unknown
    description: str


@dataclass(frozen=True)
class Holding:
    ticker: str
    name: str
    quantity: float
    price: float          # the current (or last close) price NH reports
    value: float          # NH's own valuation, in the holding's currency
    average_cost: float
    currency: str
    profit_pct: float     # NH's profit rate, in percent


@dataclass(frozen=True)
class Balance:
    market: str           # kr | us | jp | ...
    currency: str
    cash: float           # 예수금 (KRW for kr, foreign cash for overseas)
    total_value: float    # 평가금액 합계 of the holdings
    holdings: tuple[Holding, ...]

    def weights(self) -> dict[str, float]:
        """Each holding's share of holdings + cash, as the fund would weigh it."""
        total = self.total_value + self.cash
        if total <= 0:
            return {}
        return {h.ticker: h.value / total for h in self.holdings}


class NHPlugReader:
    """Accounts and balances, read-only, in the fund's own terms."""

    def __init__(self, client: NHPlugClient | None = None) -> None:
        self._client = client or NHPlugClient()

    @property
    def environment(self) -> str:
        return self._client.environment

    def accounts(self) -> list[NHAccount]:
        data = self._checked(ACCOUNTS_PATH, self._client.call(ACCOUNTS_PATH, {}), "Output_0")
        out = []
        for row in _many(data.get("Output_0")):
            code = str(row.get("acct_type") or "").strip()
            env, text = ACCOUNT_TYPES.get(code, ("unknown", f"unknown type {code or '-'}"))
            out.append(NHAccount(number=str(row.get("acct_no") or "").strip(), type=code,
                                 environment=env, description=text))
        return out

    def default_account(self, account: str | None = None) -> str:
        """*account*, else NHPLUG_DEFAULT_ACCOUNT, else the only account usable here."""
        account = account or os.environ.get("NHPLUG_DEFAULT_ACCOUNT")
        if account:
            return account
        usable = [a for a in self.accounts() if a.environment == self.environment]
        if len(usable) == 1:
            return usable[0].number
        listed = ", ".join(a.number for a in usable) or "none"
        raise NHError(f"name an account (--account or NHPLUG_DEFAULT_ACCOUNT); usable here: {listed}")

    def domestic(self, account: str) -> Balance:
        data = self._checked(KR_BALANCE_PATH, self._client.call(KR_BALANCE_PATH, {
            "act_no": account, "bnc_bse_cd": "5", "ltg_aot_dit_cd": "9", "aet_bse": "2",
            "qut_dit_cd": "UNT", "aly_qut_cd": "1",
        }), "Output_0")
        summary = _one(data.get("Output_0"))
        holdings = tuple(
            Holding(ticker=str(r.get("iem_cd") or "").strip(), name=str(r.get("iem_nm") or "").strip(),
                    quantity=_number(r.get("itg_bnc_qty")), price=_number(r.get("now_pr")),
                    value=_number(r.get("eal_amt")), average_cost=_number(r.get("phs_pr")),
                    currency="KRW", profit_pct=_number(r.get("pft_rt")))
            for r in _many(data.get("Output_1")) if _number(r.get("itg_bnc_qty")) > 0
        )
        return Balance(market="kr", currency="KRW", cash=_number(summary.get("dca")),
                       total_value=sum(h.value for h in holdings), holdings=holdings)

    def overseas(self, account: str, market: str = "us") -> Balance:
        if market not in MARKETS:
            raise NHError(f"unknown market {market!r}; one of {', '.join(MARKETS)}")
        currency = CURRENCIES[market]
        data = self._checked(US_BALANCE_PATH, self._client.call(US_BALANCE_PATH, {
            "act_no": account, "qut_iqr_dit_cd": "9", "fc_sec_trd_nat_cd": MARKETS[market],
            "cur_cd": currency, "xns_dit_cd": "1",
        }), "Output_0")
        summary = _one(data.get("Output_0"))
        holdings = tuple(
            Holding(ticker=str(r.get("iem_cd") or "").strip().upper(), name=str(r.get("iem_nm") or "").strip(),
                    quantity=_number(r.get("cns_bse_bnc_qty")), price=_number(r.get("fc_sec_end_pr")),
                    value=_number(r.get("fc_eal_amt")),
                    average_cost=_number(r.get("fc_avg_phs_pr") or r.get("fc_phs_uit_pr")),
                    currency=str(r.get("cur_cd") or currency).strip() or currency,
                    profit_pct=_number(r.get("eal_pft_rt")))
            for r in _many(data.get("Output_1")) if _number(r.get("cns_bse_bnc_qty")) > 0
        )
        return Balance(market=market, currency=currency, cash=_number(summary.get("fc_dca")),
                       total_value=sum(h.value for h in holdings), holdings=holdings)

    @staticmethod
    def _checked(path: str, data: dict, required: str) -> dict:
        """HTTP 200 with no data block is NH saying no in words: surface them."""
        if required not in data:
            raise NHError(f"NH {path}: {data.get('rsp_msg') or 'no data'} (rsp_cd {data.get('rsp_cd')})")
        return data


def _one(block) -> dict:
    if isinstance(block, list):
        return block[0] if block else {}
    return block or {}


def _many(block) -> list[dict]:
    if block is None:
        return []
    return block if isinstance(block, list) else [block]
