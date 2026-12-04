"""토스 서버 조건주문(OCO)으로 거는 자동 손절·익절 — 공식 스펙 형식의 가짜 응답으로 검증."""
import json
import urllib.parse
from datetime import timedelta

import pytest

import kstock_bot.toss as toss
from kstock_bot.config import Config
from kstock_bot.models import Position
from kstock_bot.net import HttpError, now_kst


class FakeToss:
    def __init__(self):
        self.calls = []
        self.co = {}            # 조건주문
        self.orders = {}        # 일반 주문
        self.deleted = []
        self.fail_co = False

    def ok(self, result):
        return json.dumps({"result": result}).encode()

    def __call__(self, url, method="GET", headers=None, data=None, **kw):
        u = urllib.parse.urlparse(url)
        q = dict(urllib.parse.parse_qsl(u.query))
        p = u.path
        self.calls.append((method, p, q, json.loads(data) if data and p != "/oauth2/token" else None))
        if p == "/oauth2/token":
            return json.dumps({"access_token": "tok", "expires_in": 3600}).encode()
        if p == "/api/v1/accounts":
            return self.ok([{"accountSeq": 7, "accountType": "BROKERAGE"}])
        if p == "/api/v1/conditional-orders" and method == "POST":
            if self.fail_co:
                raise HttpError(400, json.dumps({"error": {"code": "invalid-request", "message": "x"}}), url)
            cid = f"co{len(self.co) + 1}"
            body = json.loads(data)
            self.co[cid] = {"conditionalOrderId": cid, "type": "OCO", "status": "WATCHING", "symbol": body["symbol"],
                            "quantity": body["quantity"], "expireDate": body["expireDate"],
                            "first": dict(body["first"], status="WATCHING", triggeredOrderId=None),
                            "second": dict(body["second"], status="WATCHING", triggeredOrderId=None), "_body": body}
            return self.ok({"conditionalOrderId": cid})
        if p == "/api/v1/conditional-orders" and method == "GET":
            rows = [{k: v for k, v in c.items() if k != "_body"} for k, c in self.co.items() if k not in self.deleted]
            return self.ok({"conditionalOrders": rows, "hasNext": False, "nextCursor": None})
        if p.startswith("/api/v1/conditional-orders/"):
            cid = p.rsplit("/", 1)[1]
            if method == "DELETE":
                self.deleted.append(cid)
                self.co[cid]["status"] = "CANCELED"
                return self.ok({"conditionalOrderId": cid})
            return self.ok({k: v for k, v in self.co[cid].items() if k != "_body"})
        if p == "/api/v1/orders" and method == "POST":
            oid = f"o{len(self.orders) + 1}"
            b = json.loads(data)
            self.orders[oid] = {"orderId": oid, "symbol": b["symbol"], "side": b["side"], "status": "FILLED",
                                "quantity": b["quantity"], "price": b.get("price"),
                                "execution": {"filledQuantity": b["quantity"], "averageFilledPrice": "9700",
                                              "filledAmount": str(9700 * int(b["quantity"])), "commission": "1", "tax": "10"}}
            return self.ok({"orderId": oid})
        if p.startswith("/api/v1/orders/") and p.endswith("/cancel"):
            oid = p.split("/")[-2]
            self.orders[oid]["status"] = "CANCELED"
            return self.ok({"orderId": oid})
        if p.startswith("/api/v1/orders/"):
            return self.ok(self.orders[p.rsplit("/", 1)[1]])
        if p == "/api/v1/holdings":
            return self.ok({"items": [
                {"symbol": "005930", "name": "삼성전자", "marketCountry": "KR", "quantity": "10",
                 "averagePurchasePrice": "10000", "lastPrice": "10100"},
                {"symbol": "AAPL", "name": "Apple", "marketCountry": "US", "quantity": "3",
                 "averagePurchasePrice": "150.5", "lastPrice": "178.5"}]})
        raise AssertionError(f"unexpected {method} {p}")


@pytest.fixture
def fake(monkeypatch):
    f = FakeToss()
    monkeypatch.setattr(toss, "request", f)
    monkeypatch.setattr(toss.time, "sleep", lambda s: None)
    return f


def broker():
    c = toss.TossClient("id", "secret")
    return toss.TossBroker(c, toss.TossMarket(c), sleep=lambda s: None)


def pos(**kw):
    d = dict(code="005930", name="삼성전자", entry=10_000, qty=10, stop=9_800, tp1=10_200, tp2=10_400,
             opened="", tp1_qty=5)
    d.update(kw)
    return Position(**d)


def test_protect_places_two_oco_groups(fake):
    b, p = broker(), pos()
    assert b.protect(p, 0.01, 1)
    bodies = [c[3] for c in fake.calls if c[1] == "/api/v1/conditional-orders" and c[0] == "POST"]
    assert [x["quantity"] for x in bodies] == ["5", "5"]
    a, bb = bodies
    assert a["type"] == "OCO" and a["orderType"] == "LIMIT"
    assert a["first"] == {"orderSide": "SELL", "triggerPrice": "10200", "orderPrice": "10200"}
    assert bb["first"]["triggerPrice"] == "10400"
    assert a["second"] == {"orderSide": "SELL", "triggerPrice": "9800", "orderPrice": "9700"}   # 손절 -1% 지정가
    assert a["expireDate"] == (now_kst().date() + timedelta(days=1)).isoformat()
    assert p.guard == "server" and [g["tp"] for g in p.orders] == ["tp1", "tp2"]


def test_protect_failure_falls_back_to_local_guard(fake):
    fake.fail_co = True
    b, p = broker(), pos()
    assert not b.protect(p, 0.01, 1)
    assert p.guard == "local" and p.orders == []


def test_poll_detects_tp1_fill(fake):
    b, p = broker(), pos()
    b.protect(p, 0.01, 1)
    fake.orders["t1"] = {"orderId": "t1", "symbol": "005930", "side": "SELL", "status": "FILLED", "quantity": "5",
                         "execution": {"filledQuantity": "5", "averageFilledPrice": "10200", "filledAmount": "51000",
                                       "commission": "8", "tax": "102"}}
    fake.co["co1"]["first"]["triggeredOrderId"] = "t1"
    fake.co["co1"]["status"] = "COMPLETED"
    exits, again = b.poll_exits(p, 10_210, Config().kr)
    assert [(e.kind, e.fill.qty, e.fill.price) for e in exits] == [("TP1", 5, 10_200)]
    assert [g["id"] for g in p.orders] == ["co2"] and not again
    assert b.poll_exits(p, 10_210)[0] == []                    # 같은 체결을 두 번 세지 않음


def test_stuck_stop_is_replaced_by_market_sell(fake):
    b, p = broker(), pos(qty=4, tp1_qty=4)
    b.protect(p, 0.01, 1)
    t = (now_kst() - timedelta(seconds=60)).isoformat() + "+09:00"
    fake.orders["s1"] = {"orderId": "s1", "symbol": "005930", "side": "SELL", "status": "PENDING", "quantity": "4",
                         "orderedAt": t, "price": "9700", "execution": {"filledQuantity": "0"}}
    fake.co["co1"]["second"]["triggeredOrderId"] = "s1"
    exits, _ = b.poll_exits(p, 9_600, Config().kr)
    assert [(e.kind, e.fill.qty) for e in exits] == [("STOP", 4)]
    sells = [o for o in fake.orders.values() if o.get("side") == "SELL" and o["orderId"].startswith("o")]
    assert sells and fake.orders["s1"]["status"] == "CANCELED"


def test_positions_and_open_conditionals(fake):
    b, p = broker(), pos()
    b.protect(p, 0.01, 1)
    held = b.positions()
    assert held["005930"] == {"qty": 10, "avg": 10_000, "name": "삼성전자", "price": 10_100}
    assert b.positions("US") == {"AAPL": {"qty": 3, "avg": 150.5, "name": "Apple", "price": 178.5}}
    opens = b.open_conditionals()
    assert [(o["id"], o["qty"], o["triggers"], o["sell"]) for o in opens] == \
        [("co1", 5, [9800, 10200], True), ("co2", 5, [9800, 10400], True)]
    b.unprotect(p)
    assert fake.deleted == ["co1", "co2"] and b.open_conditionals() == [] and p.orders == []


def test_us_limit_order_uses_cents(fake):
    b = broker()
    b.buy("AAPL", 2, 231.5, wait_sec=0)
    body = [c[3] for c in fake.calls if c[1] == "/api/v1/orders" and c[0] == "POST"][0]
    assert body["price"] == "231.50" and body["orderType"] == "LIMIT"


def test_stop_waits_for_cancel_confirmation_before_selling_remainder(fake, monkeypatch):
    b, p = broker(), pos(qty=4, tp1_qty=4)
    b.protect(p, 0.01)
    order = {"orderId": "s1", "symbol": p.code, "side": "SELL", "status": "PENDING_CANCEL",
             "orderedAt": (now_kst() - timedelta(minutes=1)).isoformat() + "+09:00",
             "execution": {"filledQuantity": "1", "averageFilledPrice": "9650", "filledAmount": "9650"}}
    fake.orders["s1"] = order
    fake.co["co1"].update(status="COMPLETED")
    fake.co["co1"]["second"]["triggeredOrderId"] = "s1"
    assert b.poll_exits(p, 9600) == ([], False)
    assert p.orders[0]["triggered"] == "s1" and len(fake.orders) == 1
    with pytest.raises(toss.TossError):
        b.unprotect(p)
    order["status"] = "CANCELED"
    exits, _ = b.poll_exits(p, 9600)
    assert [(ex.kind, ex.fill.qty) for ex in exits] == [("STOP", 1), ("STOP", 3)]
    assert not b.poll_exits(p, 9600)[0] and len(fake.orders) == 2


def test_unconfirmed_order_blocks_duplicate_after_restart(fake, tmp_path, monkeypatch):
    b = broker()
    path = tmp_path / "pending_orders.json"
    b.order_file = path
    monkeypatch.setattr(b, "_finish", lambda *args: {"status": "PENDING_CANCEL"})
    with pytest.raises(toss.TossError, match="미확정"):
        b.buy("AAPL", 1, 150)
    resumed = toss.TossBroker(b.c, b.m, order_file=path)
    with pytest.raises(toss.TossError, match="확인 필요"):
        resumed.buy("AAPL", 1, 150)
    assert len(fake.orders) == 1


def test_unconfirmed_protection_blocks_duplicate_after_restart(fake, tmp_path, monkeypatch):
    b, p = broker(), pos()
    b.order_file = tmp_path / "pending_orders.json"
    original = b.c.call

    def lose_reply(method, path, *args, **kwargs):
        result = original(method, path, *args, **kwargs)
        if method == "POST" and path == "/api/v1/conditional-orders":
            raise TimeoutError()
        return result

    monkeypatch.setattr(b.c, "call", lose_reply)
    with pytest.raises(TimeoutError):
        b.protect(p, 0.01)
    resumed = toss.TossBroker(b.c, b.m, order_file=b.order_file)
    with pytest.raises(toss.TossError):
        resumed.protect(p, 0.01)
    with pytest.raises(toss.TossError):
        resumed.sell(p.code, p.qty)
    assert len(fake.co) == 1 and not fake.orders


def test_filled_sell_is_blocked_until_accounted(fake, tmp_path):
    b = broker()
    b.order_file = tmp_path / "pending_orders.json"
    fill = b.sell("AAPL", 1, wait_sec=0)
    resumed = toss.TossBroker(b.c, b.m, order_file=b.order_file)
    with pytest.raises(toss.TossError):
        resumed.sell("AAPL", 1, wait_sec=0)
    resumed.confirm_fill_recorded(fill)
    assert not toss.TossBroker(b.c, b.m, order_file=b.order_file).pending
