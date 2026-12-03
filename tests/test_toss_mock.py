"""토스 API 연동부를 공식 스펙 형식의 가짜 응답으로 검증 (실제 네트워크 호출 없음)."""
import json
import urllib.parse

import pytest

import kstock_bot.toss as toss
from kstock_bot.net import HttpError


class FakeToss:
    def __init__(self):
        self.calls = []
        self.orders = {}
        self.fill_buy = True

    def __call__(self, url, method="GET", headers=None, data=None, **kw):
        u = urllib.parse.urlparse(url)
        q = dict(urllib.parse.parse_qsl(u.query))
        self.calls.append((method, u.path, q, headers or {}, data))
        p = u.path
        if p == "/oauth2/token":
            assert headers["Content-Type"] == "application/x-www-form-urlencoded"
            assert b"grant_type=client_credentials" in data
            return json.dumps({"access_token": "tok", "token_type": "Bearer", "expires_in": 3600}).encode()
        assert headers["Authorization"] == "Bearer tok"
        if p == "/api/v1/accounts":
            return json.dumps({"result": [{"accountNo": "123", "accountSeq": 7, "accountType": "BROKERAGE"}]}).encode()
        if p.startswith("/api/v1/orders") or p in ("/api/v1/holdings", "/api/v1/buying-power"):
            assert headers["X-Tossinvest-Account"] == "7"
        if p == "/api/v1/buying-power":
            return json.dumps({"result": {"currency": "KRW", "cashBuyingPower": "2500000"}}).encode()
        if p == "/api/v1/holdings":
            return json.dumps({"result": {"items": [{"symbol": "005930", "marketCountry": "KR", "quantity": "5"}]}}).encode()
        if p == "/api/v1/prices":
            return json.dumps({"result": [{"symbol": s, "lastPrice": "70100", "currency": "KRW"}
                                          for s in q["symbols"].split(",")]}).encode()
        if p == "/api/v1/orders" and method == "POST":
            body = json.loads(data)
            oid = f"o{len(self.orders) + 1}"
            self.orders[oid] = body
            return json.dumps({"result": {"orderId": oid, "clientOrderId": body.get("clientOrderId")}}).encode()
        if p.startswith("/api/v1/orders/") and p.endswith("/cancel"):
            return json.dumps({"result": {"orderId": "c1"}}).encode()
        if p.startswith("/api/v1/orders/"):
            oid = p.rsplit("/", 1)[1]
            body = self.orders[oid]
            filled = body["side"] == "SELL" or self.fill_buy
            qty = body["quantity"] if filled else "0"
            return json.dumps({"result": {
                "orderId": oid, "symbol": body["symbol"], "side": body["side"], "orderType": body["orderType"],
                "status": "FILLED" if filled else "CANCELED", "quantity": body["quantity"],
                "execution": {"filledQuantity": qty, "averageFilledPrice": "70000" if filled else None,
                              "filledAmount": str(70000 * int(qty)) if filled else None,
                              "commission": "10" if filled else None,
                              "tax": ("140" if body["side"] == "SELL" else None) if filled else None}}}).encode()
        if p == "/api/v1/candles":
            assert q["interval"] in ("1m", "1d")
            return json.dumps({"result": {"candles": [
                {"timestamp": "2026-12-02T00:00:00+09:00", "openPrice": "1", "highPrice": "2", "lowPrice": "1",
                 "closePrice": "2", "volume": "10", "currency": "KRW"},
                {"timestamp": "2026-12-01T00:00:00+09:00", "openPrice": "1", "highPrice": "1", "lowPrice": "1",
                 "closePrice": "1", "volume": "10", "currency": "KRW"}], "nextBefore": None}}).encode()
        if p == "/api/v1/stocks/all":
            return json.dumps({"result": [
                {"symbol": "005930", "name": "삼성전자", "securityType": "STOCK", "isCommonShare": True, "isinCode": "x"},
                {"symbol": "123456", "name": "미래스팩1호", "securityType": "STOCK", "isCommonShare": True, "isinCode": "y"}]}).encode()
        raise AssertionError(f"unexpected {method} {p}")


@pytest.fixture
def fake(monkeypatch):
    f = FakeToss()
    monkeypatch.setattr(toss, "request", f)
    monkeypatch.setattr(toss.time, "sleep", lambda s: None)
    return f


def client():
    return toss.TossClient("id", "secret")


def test_buy_limit_and_fill(fake):
    c = client()
    b = toss.TossBroker(c, toss.TossMarket(c))
    f = b.buy("005930", 3, 70100)
    body = fake.orders["o1"]
    assert body["side"] == "BUY" and body["orderType"] == "LIMIT" and body["quantity"] == "3" and body["price"] == "70100"
    assert body["clientOrderId"].startswith("kb-") and len(body["clientOrderId"]) <= 36
    assert f.qty == 3 and f.price == 70000 and f.cost == 10 and f.net == 210_010


def test_unfilled_buy_returns_none(fake):
    fake.fill_buy = False
    c = client()
    assert toss.TossBroker(c, toss.TossMarket(c)).buy("005930", 3, 70100) is None


def test_sell_market(fake):
    c = client()
    f = toss.TossBroker(c, toss.TossMarket(c)).sell("005930", 2)
    assert fake.orders["o1"]["orderType"] == "MARKET" and "price" not in fake.orders["o1"]
    assert f.net == 140_000 - 150


def test_account_cash_holdings_prices(fake):
    c = client()
    m = toss.TossMarket(c)
    b = toss.TossBroker(c, m)
    assert b.cash() == 2_500_000 and b.holdings() == {"005930": 5}
    assert m.last_prices(["005930", "000660"]) == {"005930": 70100.0, "000660": 70100.0}


def test_universe_excludes_spac_and_daily_excludes_today(fake):
    m = toss.TossMarket(client())
    names = [s.name for s in m.universe()]
    assert "삼성전자" in names and not any("스팩" in n for n in names)
    d = m.daily_candles("005930", 80)
    assert [c.close for c in d] == [1, 2]          # 과거→최근 순서


def test_error_envelope(monkeypatch):
    def boom(url, **kw):
        if "oauth2" in url:
            return json.dumps({"access_token": "tok", "expires_in": 3600}).encode()
        raise HttpError(400, json.dumps({"error": {"code": "invalid-tick-size", "message": "호가 단위 오류"}}), url)
    monkeypatch.setattr(toss, "request", boom)
    with pytest.raises(toss.TossError, match="invalid-tick-size"):
        client().call("GET", "/api/v1/prices", {"symbols": "005930"})
