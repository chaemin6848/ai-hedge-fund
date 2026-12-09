"""NH PLUG — the read-only client against a fake HTTP session (no network)."""

import argparse
import json
from datetime import datetime

import pytest

from hedge_fund.backtesting.test_fund import FakeAnalyst, FakeDataClient
from hedge_fund.data import sessions
from hedge_fund.fund import Fund, FundSpec
from hedge_fund.live.nh import NHError, NHPlugClient, NHPlugReader
from hedge_fund.live.nh_cli import run_nh

BASE = "https://api.nhplug.com:8443"


class Response:
    def __init__(self, status, body):
        self.status_code = status
        self._body = body
        self.text = json.dumps(body, ensure_ascii=False) if body is not None else ""

    def json(self):
        if self._body is None:
            raise ValueError("no body")
        return self._body


class FakeNH:
    """Serves /oauth2/token and the read paths; records every request."""

    def __init__(self, routes=None):
        self.routes = dict(routes or {})
        self.requests = []
        self.tokens_issued = 0
        self.reject_next_with_401 = False

    def post(self, url, headers=None, data=None, params=None, timeout=None):
        self.requests.append({"url": url, "headers": headers, "data": data, "params": params})
        if url.endswith("/oauth2/token"):
            self.tokens_issued += 1
            return Response(200, {"access_token": f"tok{self.tokens_issued}", "expires_in": 86400})
        if self.reject_next_with_401:
            self.reject_next_with_401 = False
            return Response(401, {"error": "invalid_token"})
        path = url.removeprefix(BASE)
        return Response(200, self.routes[path])


ACCOUNTS = {"rsp_cd": "00000", "rsp_msg": "조회완료",
            "Output_0": [{"acct_no": "20012345601", "acct_type": "01"},
                         {"acct_no": "99900000003", "acct_type": "03"}]}
KR = {"rsp_cd": "00000", "Output_0": {"dca": "1,500,000", "tot_aet_amt": "3000000"},
      "Output_1": [{"iem_cd": "005930", "iem_nm": "삼성전자", "itg_bnc_qty": "20", "now_pr": "75000",
                    "eal_amt": "1500000", "phs_pr": "70000", "pft_rt": "7.14"},
                   {"iem_cd": "000660", "iem_nm": "SK하이닉스", "itg_bnc_qty": "0", "now_pr": "1", "eal_amt": "0"}]}
US = {"rsp_cd": "00000", "Output_0": {"fc_dca": "1000.00", "fc_eal_amt": "3000.00"},
      "Output_1": [{"iem_cd": "aapl", "iem_nm": "애플", "cns_bse_bnc_qty": "10", "fc_sec_end_pr": "200.0",
                    "fc_eal_amt": "2000.0", "fc_avg_phs_pr": "180", "cur_cd": "USD", "eal_pft_rt": "11.1"},
                   {"iem_cd": "MSFT", "iem_nm": "마이크로소프트", "cns_bse_bnc_qty": "2", "fc_sec_end_pr": "500",
                    "fc_eal_amt": "1000.0", "cur_cd": "USD", "eal_pft_rt": "-2.5"}]}
ROUTES = {"/n2/acctinfo": ACCOUNTS, "/krstock/inquiry/v1/balance": KR, "/gbstock/inquiry/v1/balance": US}


@pytest.fixture
def nh(tmp_path, monkeypatch):
    monkeypatch.delenv("NHPLUG_DEFAULT_ACCOUNT", raising=False)
    fake = FakeNH(ROUTES)
    client = NHPlugClient("key", "secret", base_url=BASE, auth_url=BASE, token_dir=tmp_path,
                          session=fake, rate_per_second=0)
    return fake, client, NHPlugReader(client)


def test_calls_send_the_input_envelope_with_a_bearer_token(nh):
    fake, client, _ = nh
    client.call("/n2/acctinfo", {})
    token, call = fake.requests
    assert token["params"] == {"appkey": "key", "appsecretkey": "secret",
                               "grant_type": "client_credentials", "scope": "oob"}
    assert call["headers"]["authorization"] == "Bearer tok1"
    assert json.loads(call["data"]) == {"Input_0": {}}


def test_the_token_is_cached_on_disk_so_a_new_process_does_not_reissue_it(nh, tmp_path):
    fake, client, _ = nh
    client.call("/n2/acctinfo")
    again = NHPlugClient("key", "secret", base_url=BASE, auth_url=BASE, token_dir=tmp_path,
                         session=fake, rate_per_second=0)
    again.call("/n2/acctinfo")
    assert fake.tokens_issued == 1
    cached = next(tmp_path.glob("nh-token-*.json"))
    assert oct(cached.stat().st_mode & 0o777) == "0o600"


def test_a_401_reissues_the_token_once(nh):
    fake, client, _ = nh
    client.call("/n2/acctinfo")
    fake.reject_next_with_401 = True
    client.call("/n2/acctinfo")
    assert fake.tokens_issued == 2


def test_order_paths_are_unreachable(nh):
    fake, client, _ = nh
    with pytest.raises(NHError, match="read-only"):
        client.call("/krstock/order/v1/cashBuy", {"iem_cd": "005930"})
    assert fake.requests == []


@pytest.mark.parametrize("base, message", [
    ("http://api.nhplug.com:8443", "https"),
    ("https://api.nhp1ug.com:8443", "not an NH PLUG host"),
    ("https://api.nhplug.com:8443/v1", "without a path"),
    ("https://api.n2plug.com:8443", "different brands"),
])
def test_credentials_only_go_to_nh_hosts(tmp_path, base, message):
    with pytest.raises(NHError, match=message):
        NHPlugClient("key", "secret", base_url=base, auth_url=BASE, token_dir=tmp_path, session=FakeNH())


def test_missing_keys_say_what_to_set(monkeypatch):
    for name in ("NHPLUG_APP_KEY", "NHPLUG_APP_SECRET", "APP_KEY", "APP_SECRET"):
        monkeypatch.delenv(name, raising=False)
    with pytest.raises(NHError, match="NHPLUG_APP_KEY"):
        NHPlugClient(session=FakeNH())


def test_accounts_and_the_default_account(nh, monkeypatch):
    _, _, reader = nh
    accounts = reader.accounts()
    assert [(a.number, a.environment) for a in accounts] == [("20012345601", "live"), ("99900000003", "mock")]
    assert reader.default_account() == "20012345601"            # the only live one on the live server
    monkeypatch.setenv("NHPLUG_DEFAULT_ACCOUNT", "123")
    assert reader.default_account() == "123"


def test_domestic_balance(nh):
    _, _, reader = nh
    kr = reader.domestic("20012345601")
    assert kr.cash == 1_500_000 and kr.total_value == 1_500_000
    assert [(h.ticker, h.quantity, h.price) for h in kr.holdings] == [("005930", 20, 75_000)]   # zero rows dropped
    assert kr.weights() == {"005930": 0.5}


def test_overseas_balance(nh):
    fake, _, reader = nh
    us = reader.overseas("20012345601")
    assert json.loads(fake.requests[-1]["data"])["Input_0"]["fc_sec_trd_nat_cd"] == "200"
    assert [h.ticker for h in us.holdings] == ["AAPL", "MSFT"]
    assert us.cash == 1000 and us.total_value == 3000
    assert us.weights() == {"AAPL": 0.5, "MSFT": 0.25}


def test_an_answer_without_data_raises_nhs_own_words(nh):
    fake, _, reader = nh
    fake.routes["/krstock/inquiry/v1/balance"] = {"rsp_cd": "40310", "rsp_msg": "계좌번호를 확인하세요"}
    with pytest.raises(NHError, match="계좌번호를 확인하세요"):
        reader.domestic("bad")


# ---------------------------------------------------------------------------
# the commands
# ---------------------------------------------------------------------------

class Quiet:
    def __init__(self):
        self.lines = []

    def print(self, *things, **kwargs):
        self.lines.extend(things)

    def status(self, *args, **kwargs):
        raise AssertionError("no spinner in tests")


def test_balance_command_prints_every_market(nh, capsys):
    fake, _, reader = nh
    run_nh(argparse.Namespace(action="balance", account=None, market="all"), None, Quiet(), reader=reader)
    out = json.loads(capsys.readouterr().out)
    assert out["account"] == "20012345601"
    assert [b["market"] for b in out["balances"]] == ["kr", "us", "jp"]
    nations = [json.loads(r["data"])["Input_0"]["fc_sec_trd_nat_cd"] for r in fake.requests
               if r["url"].endswith("/gbstock/inquiry/v1/balance")]
    assert nations == ["200", "070"]


def test_balance_all_survives_one_market_refusing(nh, capsys):
    fake, _, reader = nh
    real_post = fake.post

    def post(url, headers=None, data=None, params=None, timeout=None):
        if data and '"070"' in data:
            fake.requests.append({"url": url, "headers": headers, "data": data, "params": params})
            return Response(200, {"rsp_cd": "40000", "rsp_msg": "해외주식 일본 미신청"})
        return real_post(url, headers=headers, data=data, params=params, timeout=timeout)

    fake.post = post
    console = Quiet()
    run_nh(argparse.Namespace(action="balance", account=None, market="all"), None, console, reader=reader)
    out = json.loads(capsys.readouterr().out)
    assert [b["market"] for b in out["balances"]] == ["kr", "us"]
    assert any("해외주식 일본 미신청" in str(line) for line in console.lines)


def test_balance_command_reads_japan_alone(nh, capsys):
    fake, _, reader = nh
    run_nh(argparse.Namespace(action="balance", account=None, market="jp"), None, Quiet(), reader=reader)
    out = json.loads(capsys.readouterr().out)
    assert [(b["market"], b["currency"]) for b in out["balances"]] == [("jp", "JPY")]
    assert json.loads(fake.requests[-1]["data"])["Input_0"]["fc_sec_trd_nat_cd"] == "070"


def test_review_sets_the_funds_target_beside_your_holdings(nh, capsys, monkeypatch, tmp_path):
    from hedge_fund.signals import ALPHA_MODEL_REGISTRY
    monkeypatch.setitem(ALPHA_MODEL_REGISTRY, "a", FakeAnalyst)

    class Clock:
        @staticmethod
        def now(tz):
            return datetime(2024, 6, 5, 12, tzinfo=tz)
    monkeypatch.setattr(sessions, "datetime", Clock)
    mandate = tmp_path / "m.yaml"
    spec = FundSpec(schema_version=2, name="reviewer",
                    strategies=[{"name": "solo", "models": [{"name": "a"}], "blend": {"mode": "long_only"}}],
                    risk={"max_position_pct": 1, "max_gross_exposure": 1}, capital=10_000)
    mandate.write_text(json.dumps(spec.model_dump()))
    data = FakeDataClient({t: {"2024-06-03": p, "2024-06-04": p} for t, p in [("AAPL", 200.0), ("MSFT", 500.0)]})
    _, _, reader = nh
    run_nh(argparse.Namespace(action="review", account=None, mandate=str(mandate)), None, Quiet(),
           reader=reader, data_client=data,
           build_fund=lambda s: Fund(s, models={"solo": [FakeAnalyst("a", {"AAPL": 1.0, "MSFT": -1.0})]}))
    out = json.loads(capsys.readouterr().out)
    rows = {r["ticker"]: r for r in out["holdings"]}
    assert out["as_of"] == "2024-06-04"
    assert rows["AAPL"]["held_weight"] == 0.5 and rows["AAPL"]["target_weight"] == pytest.approx(1.0)
    assert rows["MSFT"]["target_weight"] == 0.0 and rows["MSFT"]["signals"] == {"a": -1.0}
