"""토스증권 Open API (공식 스펙 1.2.x 기준: https://openapi.tossinvest.com/openapi-docs/latest/openapi.json)

준비물 (토스증권 WTS → 설정 → Open API):
  1) client_id / client_secret 발급 → 환경변수 TOSS_CLIENT_ID / TOSS_CLIENT_SECRET
  2) '허용 IP 관리'에 이 PC의 공인 IP 등록 (안 하면 403 ip-not-allowed)
  3) (선택) TOSS_ACCOUNT_SEQ — 비우면 첫 번째 종합매매 계좌를 사용
"""
import json
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timedelta
from typing import Dict, List, Optional

from .indicators import aggregate
from .models import Candle, StockInfo
from .net import KST, HttpError, now_kst, num, request

BASE = "https://openapi.tossinvest.com"


class TossError(RuntimeError):
    pass


class TossClient:
    def __init__(self, client_id: str, client_secret: str, account_seq: Optional[int] = None):
        self.client_id, self.client_secret = client_id, client_secret
        self._token, self._exp = None, 0.0
        self._lock = threading.Lock()
        self._last_call: Dict[str, float] = {}
        self.account_seq = account_seq

    # ---- 인증
    def token(self) -> str:
        with self._lock:
            if self._token and time.time() < self._exp - 60:
                return self._token
            body = urllib.parse.urlencode({"grant_type": "client_credentials", "client_id": self.client_id,
                                           "client_secret": self.client_secret}).encode()
            try:
                raw = request(f"{BASE}/oauth2/token", method="POST", data=body,
                              headers={"Content-Type": "application/x-www-form-urlencoded"})
            except HttpError as e:
                hint = " (허용 IP에 이 PC의 공인 IP를 등록했는지 확인)" if e.status == 403 else ""
                raise TossError(f"토스 토큰 발급 실패: {e}{hint}") from None
            d = json.loads(raw)
            self._token, self._exp = d["access_token"], time.time() + int(d.get("expires_in", 3600))
            return self._token

    def _pace(self, group: str, per_sec: float) -> None:
        with self._lock:
            gap = 1.0 / per_sec
            wait = self._last_call.get(group, 0) + gap - time.time()
            if wait > 0:
                time.sleep(wait)
            self._last_call[group] = time.time()

    def call(self, method: str, path: str, params: dict = None, body: dict = None,
             account: bool = False, group: str = "DEFAULT", per_sec: float = 4) -> dict:
        self._pace(group, per_sec)
        headers = {"Authorization": f"Bearer {self.token()}", "Accept": "application/json"}
        if account:
            headers["X-Tossinvest-Account"] = str(self.account())
        url = BASE + path
        if params:
            url += "?" + urllib.parse.urlencode({k: v for k, v in params.items() if v is not None})
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            headers["Content-Type"] = "application/json"
        try:
            raw = request(url, method=method, headers=headers, data=data)
        except HttpError as e:
            if e.status == 401:                       # 토큰 만료/무효 → 한 번 재발급 후 재시도
                self._token = None
                headers["Authorization"] = f"Bearer {self.token()}"
                raw = request(url, method=method, headers=headers, data=data)
            else:
                try:
                    err = json.loads(e.body).get("error", {})
                    raise TossError(f"{err.get('code')}: {err.get('message')} {err.get('data') or ''}") from None
                except (ValueError, AttributeError):
                    raise TossError(str(e)) from None
        d = json.loads(raw) if raw else {}
        return d.get("result", d)

    def account(self) -> int:
        if self.account_seq is None:
            accts = self.call("GET", "/api/v1/accounts", group="ACCOUNT", per_sec=1)
            brokerage = [a for a in accts if a.get("accountType") == "BROKERAGE"]
            if not brokerage:
                raise TossError("종합매매(BROKERAGE) 계좌가 없습니다")
            self.account_seq = int(brokerage[0]["accountSeq"])
        return self.account_seq


def _ts(s: str) -> datetime:
    """'2026-12-03T09:01:00+09:00' → 한국시간 naive datetime"""
    dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
    if dt.tzinfo:
        dt = dt.astimezone(KST).replace(tzinfo=None)
    return dt


def _candles(rows: List[dict], minute_end: bool) -> List[Candle]:
    out = []
    for r in reversed(rows):                                  # 최신순 → 과거순
        ts = _ts(r["timestamp"])
        if minute_end:
            ts -= timedelta(minutes=1)                         # 1m 봉은 '종료 시각' → 시작 시각으로 통일
        out.append(Candle(ts, num(r["openPrice"]), num(r["highPrice"]), num(r["lowPrice"]),
                          num(r["closePrice"]), num(r["volume"])))
    return out


class TossMarket:
    name = "토스증권 Open API"

    def __init__(self, client: TossClient):
        self.c = client
        self._universe: List[StockInfo] = []
        self._universe_day = None
        self._daily_cache: Dict[str, List[Candle]] = {}
        self._daily_day = None

    def universe(self) -> List[StockInfo]:
        """코스피·코스닥 보통주 전체 (스팩 제외). 하루 1번만 조회."""
        today = now_kst().date()
        if self._universe_day == today:
            return self._universe
        out = []
        for market in ("KOSPI", "KOSDAQ"):
            rows = self.c.call("GET", "/api/v1/stocks/all",
                               {"market": market, "securityType": "STOCK", "commonShare": "true"},
                               group="STOCK_ALL", per_sec=0.9)
            for r in rows:
                if "스팩" in r.get("name", ""):
                    continue
                detail = r.get("koreanMarketDetail") or {}
                bad = detail.get("krxTradingSuspended") or detail.get("liquidationTrading")
                out.append(StockInfo(r["symbol"], r.get("name", ""), market, tradable=not bad))
        self._universe, self._universe_day = out, today
        return out

    def is_tradable_now(self, code: str) -> bool:
        """거래정지·정리매매·투자경고/위험·단기과열이면 False (관심종목 확정 직전에 확인)."""
        info = self.c.call("GET", "/api/v1/stocks", {"symbols": code}, group="STOCK", per_sec=4)
        d = (info[0].get("koreanMarketDetail") or {}) if info else {}
        if d.get("krxTradingSuspended") or d.get("liquidationTrading"):
            return False
        return not self.warnings(code)

    def warnings(self, code: str) -> List[str]:
        """투자경고·투자위험·단기과열·정리매매 중 오늘 활성인 것."""
        rows = self.c.call("GET", f"/api/v1/stocks/{code}/warnings", group="STOCK", per_sec=4)
        today = now_kst().strftime("%Y-%m-%d")
        bad = {"LIQUIDATION_TRADING", "OVERHEATED", "INVESTMENT_WARNING", "INVESTMENT_RISK"}
        return [r["warningType"] for r in rows if r.get("warningType") in bad
                and (r.get("startDate") or "0") <= today <= (r.get("endDate") or "9")]

    def daily_candles(self, code: str, count: int = 80) -> List[Candle]:
        """어제까지의 일봉 (오늘 진행 중인 봉 제외). 같은 날 반복 호출은 캐시."""
        today = now_kst().date()
        if self._daily_day != today:
            self._daily_cache, self._daily_day = {}, today
        if code not in self._daily_cache:
            rows = self.c.call("GET", "/api/v1/candles", {"symbol": code, "interval": "1d", "count": 100},
                               group="MARKET_DATA_CHART", per_sec=15)["candles"]
            self._daily_cache[code] = [c for c in _candles(rows, False) if c.ts.date() < today]
        return self._daily_cache[code][-count:]

    def minute_raw(self, code: str, day: str = None, before: str = None, pages: int = 4) -> List[Candle]:
        """1분봉 (KRX 정규장 09:00~15:30만). day='YYYYMMDD' 미지정 시 오늘."""
        day = day or now_kst().strftime("%Y%m%d")
        target = datetime.strptime(day, "%Y%m%d").date()
        if before is None and target < now_kst().date():
            before = f"{target.isoformat()}T15:31:00+09:00"
        out: List[Candle] = []
        for _ in range(pages):
            res = self.c.call("GET", "/api/v1/candles", {"symbol": code, "interval": "1m", "count": 200, "before": before},
                              group="MARKET_DATA_CHART", per_sec=15)
            got = _candles(res["candles"], True)
            out = got + out
            before = res.get("nextBefore")
            if not before or not got or got[0].ts <= datetime.combine(target, datetime.min.time()).replace(hour=9):
                break
        return [c for c in out if c.ts.date() == target and (9, 0) <= (c.ts.hour, c.ts.minute) < (15, 30)]

    def intraday_candles(self, code: str, minutes: int = 5) -> List[Candle]:
        return aggregate(self.minute_raw(code), minutes)

    def index_change(self, market: str) -> float:
        rows = self.c.call("GET", f"/api/v1/market-indicators/{market}/candles", {"interval": "1d", "count": 2},
                           group="MARKET_INDICATOR_CHART", per_sec=4)["candles"]
        if len(rows) < 2:
            return 0.0
        last, prev = num(rows[0]["closePrice"]), num(rows[1]["closePrice"])
        if _ts(rows[0]["timestamp"]).date() < now_kst().date():   # 오늘 봉이 아직 없으면 0
            return 0.0
        return last / prev - 1 if prev else 0.0

    def last_prices(self, codes: List[str]) -> Dict[str, float]:
        out = {}
        for i in range(0, len(codes), 200):
            for r in self.c.call("GET", "/api/v1/prices", {"symbols": ",".join(codes[i:i + 200])},
                                 group="MARKET_DATA", per_sec=10):
                out[r["symbol"]] = num(r["lastPrice"])
        return out

    def last_price(self, code: str) -> float:
        return self.last_prices([code])[code]

    def is_open_day(self) -> bool:
        d = self.c.call("GET", "/api/v1/market-calendar/KR", group="MARKET_INFO", per_sec=2)
        return bool((d.get("today") or {}).get("integrated"))

    def flows(self, code: str, days: int = 5) -> List[dict]:
        res = self.c.call("GET", f"/api/v1/stocks/{code}/investor-trading", {"count": days},
                          group="STOCK_TRADING_TREND", per_sec=8)
        return [{"date": r["date"], "foreign": num((r.get("foreigner") or {}).get("netBuyVolume")),
                 "institution": num((r.get("institution") or {}).get("netBuyVolume"))} for r in res.get("records", [])]


# ---------------------------------------------------------------- 실주문
class TossBroker:
    """실제 토스증권 계좌로 주문. 매수=지정가(추격 금지 가격), 매도=시장가."""
    real = True

    def __init__(self, client: TossClient, market: TossMarket):
        self.c, self.m = client, market

    def cash(self) -> float:
        d = self.c.call("GET", "/api/v1/buying-power", {"currency": "KRW"}, account=True, group="ORDER_INFO", per_sec=2)
        return num(d.get("cashBuyingPower"))

    def holdings(self) -> Dict[str, int]:
        d = self.c.call("GET", "/api/v1/holdings", account=True, group="ASSET", per_sec=4)
        return {i["symbol"]: int(num(i["quantity"])) for i in d.get("items", []) if i.get("marketCountry") == "KR"}

    def _order(self, body: dict) -> str:
        body["clientOrderId"] = "kb-" + uuid.uuid4().hex[:24]
        return self.c.call("POST", "/api/v1/orders", body=body, account=True, group="ORDER", per_sec=5)["orderId"]

    def _detail(self, order_id: str) -> dict:
        return self.c.call("GET", f"/api/v1/orders/{order_id}", account=True, group="ORDER_HISTORY", per_sec=4)

    def _wait(self, order_id: str, seconds: int) -> dict:
        end = time.time() + seconds
        d = self._detail(order_id)
        while time.time() < end and d["status"] in ("PENDING", "PARTIAL_FILLED", "PENDING_REPLACE"):
            time.sleep(2)
            d = self._detail(order_id)
        return d

    @staticmethod
    def _fill(d: dict, side: str):
        from .broker import Fill
        ex = d.get("execution") or {}
        qty = int(num(ex.get("filledQuantity")))
        if qty <= 0:
            return None
        price = num(ex.get("averageFilledPrice"))
        cost = num(ex.get("commission")) + num(ex.get("tax"))
        amount = num(ex.get("filledAmount")) or price * qty
        net = amount + cost if side == "BUY" else amount - cost
        return Fill(side, d["symbol"], qty, price, cost, net, d.get("orderId", ""))

    def _finish(self, oid: str, wait_sec: int) -> dict:
        """체결을 기다리고, 시간 안에 다 안 되면 남은 물량은 취소 (중복 주문 방지)."""
        d = self._wait(oid, wait_sec)
        if d["status"] in ("PENDING", "PARTIAL_FILLED"):
            try:
                self.c.call("POST", f"/api/v1/orders/{oid}/cancel", body={}, account=True, group="ORDER", per_sec=5)
            except TossError:
                pass
            time.sleep(1)
            d = self._detail(oid)
        return d

    def buy(self, code: str, qty: int, limit_price: int, wait_sec: int = 30):
        oid = self._order({"symbol": code, "side": "BUY", "orderType": "LIMIT",
                           "quantity": str(int(qty)), "price": str(int(limit_price))})
        return self._fill(self._finish(oid, wait_sec), "BUY")

    def sell(self, code: str, qty: int, wait_sec: int = 30):
        oid = self._order({"symbol": code, "side": "SELL", "orderType": "MARKET", "quantity": str(int(qty))})
        return self._fill(self._finish(oid, wait_sec), "SELL")
