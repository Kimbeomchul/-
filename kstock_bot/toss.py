"""토스증권 Open API (공식 스펙 1.2.x 기준: https://openapi.tossinvest.com/openapi-docs/latest/openapi.json)

준비물 (토스증권 WTS → 설정 → Open API):
  1) client_id / client_secret 발급 → 환경변수 TOSS_CLIENT_ID / TOSS_CLIENT_SECRET
  2) '허용 IP 관리'에 이 PC의 공인 IP 등록 (안 하면 403 ip-not-allowed)
  3) (선택) TOSS_ACCOUNT_SEQ — 비우면 첫 번째 종합매매 계좌를 사용

토큰은 클라이언트당 1개만 유효하다 (새로 받으면 이전 토큰 무효). 그래서 봇 프로세스 하나가 TossClient 하나를 쥐고,
Claude 가 쓰는 데이터 도구(MCP)도 이 프로세스의 로컬 API 를 거쳐서 같은 토큰을 쓴다.
"""
import json
import threading
import time
import urllib.parse
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional, Tuple

from .brackets import Exit, legs, stop_limit
from .indicators import aggregate
from .models import Candle, Fill, Position, StockInfo
from .net import KST, HttpError, now_kst, num, request
from .px import market_of, px_str
from .sessions import local_today

BASE = "https://openapi.tossinvest.com"


class TossError(RuntimeError):
    def __init__(self, msg: str, code: str = "", status: int = 0):
        super().__init__(msg)
        self.code = code
        self.status = status


class TossClient:
    def __init__(self, client_id: str, client_secret: str, account_seq: Optional[int] = None):
        self.client_id, self.client_secret = client_id, client_secret
        self._token, self._exp = None, 0.0
        self._lock = threading.Lock()
        self._pace_lock = threading.Lock()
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
        with self._pace_lock:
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
            try:
                raw = request(url, method=method, headers=headers, data=data, retries=3 if method == "GET" else 1)
            except HttpError as e:
                if e.status != 401:
                    raise
                self._token = None                  # 토큰 만료/무효 → 한 번 재발급 후 재시도
                headers["Authorization"] = f"Bearer {self.token()}"
                raw = request(url, method=method, headers=headers, data=data, retries=3 if method == "GET" else 1)
        except HttpError as e:
            try:
                err = json.loads(e.body).get("error", {})
            except (ValueError, AttributeError):
                raise TossError(str(e), str(e.status), e.status) from None
            raise TossError(f"{err.get('code')}: {err.get('message')} {err.get('data') or ''}",
                            err.get("code") or str(e.status), e.status) from None
        d = json.loads(raw) if raw else {}
        return d.get("result", d) if isinstance(d, dict) else d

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
        self._daily: Dict[str, tuple] = {}
        self._info: Dict[str, dict] = {}
        self._fx = (0.0, None)
        self._cal: Dict[str, tuple] = {}

    # ------------------------------------------------------------ 종목 정보
    def universe(self) -> List[StockInfo]:
        """코스피·코스닥 보통주 전체 (스팩 제외). 하루 1번만 조회. (분봉 수집용)"""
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

    def stock_info(self, symbols: List[str]) -> Dict[str, dict]:
        """이름·시장·종류·발행주식수 등. 하루 동안 캐시."""
        today = now_kst().date().isoformat()
        need = [s for s in dict.fromkeys(symbols) if self._info.get(s, {}).get("_day") != today]
        for i in range(0, len(need), 100):
            for r in self.c.call("GET", "/api/v1/stocks", {"symbols": ",".join(need[i:i + 100])},
                                 group="STOCK", per_sec=4):
                d = r.get("koreanMarketDetail") or {}
                self._info[r["symbol"]] = {
                    "_day": today, "name": r.get("name") or r.get("englishName") or r["symbol"],
                    "english_name": r.get("englishName"), "market": r.get("market"),
                    "type": r.get("securityType"), "common": r.get("isCommonShare"), "status": r.get("status"),
                    "shares": num(r.get("sharesOutstanding")), "leverage": r.get("leverageFactor"),
                    "suspended": bool(d.get("krxTradingSuspended") or d.get("nxtTradingSuspended")),
                    "liquidation": bool(d.get("liquidationTrading")),
                }
        return {s: self._info[s] for s in symbols if s in self._info}

    def names(self, symbols: List[str]) -> Dict[str, str]:
        try:
            return {s: v["name"] for s, v in self.stock_info(symbols).items()}
        except Exception:
            return {}

    def is_tradable_now(self, code: str) -> bool:
        info = self.stock_info([code]).get(code, {})
        if info.get("suspended") or info.get("liquidation"):
            return False
        return not (market_of(code) == "KR" and self.warnings(code))

    def warnings(self, code: str) -> List[str]:
        """(국장) 투자경고·투자위험·단기과열·정리매매 중 오늘 활성인 것."""
        rows = self.c.call("GET", f"/api/v1/stocks/{code}/warnings", group="STOCK", per_sec=4)
        today = now_kst().strftime("%Y-%m-%d")
        bad = {"LIQUIDATION_TRADING", "OVERHEATED", "INVESTMENT_WARNING", "INVESTMENT_RISK"}
        return [r["warningType"] for r in rows if r.get("warningType") in bad
                and (r.get("startDate") or "0") <= today <= (r.get("endDate") or "9")]

    # ------------------------------------------------------------ 시세
    def daily(self, symbol: str, count: int = 100) -> List[Candle]:
        """일봉 (오늘 진행 중인 봉 포함, 과거→최근). 1분 캐시."""
        hit = self._daily.get(symbol)
        if hit and time.time() - hit[0] < 60 and len(hit[1]) >= min(count, hit[2]):
            return hit[1][-count:]
        rows = self.c.call("GET", "/api/v1/candles", {"symbol": symbol, "interval": "1d", "count": min(200, max(count, 30))},
                           group="MARKET_DATA_CHART", per_sec=15)["candles"]
        cs = _candles(rows, False)
        self._daily[symbol] = (time.time(), cs, len(cs))
        return cs[-count:]

    def daily_candles(self, code: str, count: int = 80) -> List[Candle]:
        """어제까지 완성된 일봉만 (규칙 엔진·분봉 수집용)."""
        today = local_today(market_of(code))
        return [c for c in self.daily(code, count + 1) if c.ts.date().isoformat() < today][-count:]

    def prev_close(self, symbol: str) -> float:
        done = self.daily_candles(symbol, 2)
        return done[-1].close if done else 0.0

    def minutes(self, symbol: str, count: int = 120) -> List[Candle]:
        """최근 1분봉 count개 (과거→최근, 시작 시각 기준). 국장은 NXT 시간대 봉도 섞여 있을 수 있음."""
        out: List[Candle] = []
        before = None
        while len(out) < count:
            res = self.c.call("GET", "/api/v1/candles", {"symbol": symbol, "interval": "1m",
                                                         "count": min(200, count - len(out)), "before": before},
                              group="MARKET_DATA_CHART", per_sec=15)
            got = _candles(res["candles"], True)
            out = got + out
            before = res.get("nextBefore")
            if not before or not got:
                break
        return out[-count:]

    def session_minutes(self, symbol: str, start: datetime, end: datetime) -> List[Candle]:
        """요청한 정규장 구간의 분봉만 조회. 마지막 봉의 종료 시각까지 포함."""
        before = (end + timedelta(minutes=1)).isoformat() + "+09:00"
        candles = {}
        cursors = set()
        while before and before not in cursors:
            cursors.add(before)
            res = self.c.call("GET", "/api/v1/candles", {"symbol": symbol, "interval": "1m",
                              "count": 200, "before": before}, group="MARKET_DATA_CHART", per_sec=15)
            batch = _candles(res["candles"], True)
            candles.update((b.ts, b) for b in batch if start <= b.ts < end)
            if not batch or min(b.ts for b in batch) <= start:
                break
            before = res.get("nextBefore")
        return [candles[t] for t in sorted(candles)]

    def minute_raw(self, code: str, day: str = None, before: str = None, pages: int = 4) -> List[Candle]:
        """(국장) 1분봉 정규장 09:00~15:30만. day='YYYYMMDD' 미지정 시 오늘."""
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

    def last_prices(self, codes: List[str]) -> Dict[str, float]:
        out = {}
        codes = list(dict.fromkeys(codes))
        for i in range(0, len(codes), 200):
            for r in self.c.call("GET", "/api/v1/prices", {"symbols": ",".join(codes[i:i + 200])},
                                 group="MARKET_DATA", per_sec=10):
                out[r["symbol"]] = num(r["lastPrice"])
        return out

    def last_price(self, code: str) -> float:
        return self.last_prices([code])[code]

    def orderbook(self, symbol: str, depth: int = 5) -> dict:
        d = self.c.call("GET", "/api/v1/orderbook", {"symbol": symbol}, group="MARKET_DATA", per_sec=10)
        asks = [(num(a["price"]), num(a["volume"])) for a in d.get("asks", [])][:depth]
        bids = [(num(b["price"]), num(b["volume"])) for b in d.get("bids", [])][:depth]
        bid, ask = (bids[0][0] if bids else 0.0), (asks[0][0] if asks else 0.0)
        mid = (bid + ask) / 2 if bid and ask else 0.0
        return {"bid": bid, "ask": ask, "spread_pct": round((ask - bid) / mid, 5) if mid else None,
                "bids": bids, "asks": asks}

    def rankings(self, market: str, kind: str = "MARKET_TRADING_AMOUNT", duration: str = "realtime",
                 count: int = 30, exclude_caution: bool = True) -> List[dict]:
        if kind in ("TOP_GAINERS", "TOP_LOSERS") and duration == "realtime":
            duration = "1d"                        # 등락률 랭킹은 realtime 미지원
        d = self.c.call("GET", "/api/v1/rankings", {"type": kind, "marketCountry": market, "duration": duration,
                                                    "count": min(100, count),
                                                    "excludeInvestmentCaution": str(exclude_caution).lower()},
                        group="RANKING", per_sec=4)
        out = []
        for r in d.get("rankings", []):
            p = r.get("price") or {}
            out.append({"rank": r["rank"], "symbol": r["symbol"], "price": num(p.get("lastPrice")),
                        "base": num(p.get("basePrice")),
                        "change": round(num(p.get("changeRate")), 4) if p.get("changeRate") is not None else None,
                        "volume": num(r.get("tradingVolume")), "amount": num(r.get("tradingAmount"))})
        return out

    # ------------------------------------------------------------ 수급 (국장)
    def flows(self, code: str, days: int = 5) -> List[dict]:
        res = self.c.call("GET", f"/api/v1/stocks/{code}/investor-trading", {"count": days},
                          group="STOCK_TRADING_TREND", per_sec=8)
        return [{"date": r["date"], "foreign": num((r.get("foreigner") or {}).get("netBuyVolume")),
                 "institution": num((r.get("institution") or {}).get("netBuyVolume")),
                 "individual": num((r.get("individual") or {}).get("netBuyVolume")) if r.get("individual") else None}
                for r in res.get("records", [])]

    def market_flows(self, index: str) -> dict:
        """코스피/코스닥 오늘 투자자별 순매수 금액 (원, 장중 잠정치)."""
        res = self.c.call("GET", f"/api/v1/market-indicators/{index}/investor-trading", {"interval": "1d", "count": 1},
                          group="MARKET_INDICATOR", per_sec=8)
        recs = res.get("records") or []
        if not recs:
            return {}
        r = recs[0]
        net = lambda k: num((r.get(k) or {}).get("buyAmount")) - num((r.get(k) or {}).get("sellAmount"))
        return {"date": r.get("date"), "foreign": net("foreigner"), "institution": net("institution"),
                "individual": net("individual")}

    def flow_rankings(self, count: int = 15) -> dict:
        """외국인·기관 순매수/순매도 상위 (국장, 거래액 기준)."""
        d = self.c.call("GET", "/api/v1/rankings/investor-trading", {"count": count}, group="RANKING", per_sec=4)
        out = {}
        for who in ("foreigner", "institution", "individual"):
            g = d.get(who) or {}
            out[who] = {"buy": [(r["symbol"], num(r.get("netBuyAmount"))) for r in g.get("netBuyRankings") or []],
                        "sell": [(r["symbol"], num(r.get("netSellAmount"))) for r in g.get("netSellRankings") or []],
                        "at": g.get("rankedAt")}
        return out

    def index_change(self, market: str) -> float:
        rows = self.c.call("GET", f"/api/v1/market-indicators/{market}/candles", {"interval": "1d", "count": 2},
                           group="MARKET_INDICATOR_CHART", per_sec=4)["candles"]
        if len(rows) < 2:
            return 0.0
        last, prev = num(rows[0]["closePrice"]), num(rows[1]["closePrice"])
        if _ts(rows[0]["timestamp"]).date() < now_kst().date():   # 오늘 봉이 아직 없으면 0
            return 0.0
        return last / prev - 1 if prev else 0.0

    def index_closes(self, market: str, count: int = 21) -> List[float]:
        """지수 일봉 종가 (과거→최근, 오늘 진행 중 봉 포함). 장 분위기 기준(평소 하루 변동폭) 계산용. 1시간 캐시."""
        cache = self.__dict__.setdefault("_ixc", {})
        hit = cache.get(market)
        if hit and time.time() - hit[0] < 3600:
            return hit[1]
        rows = self.c.call("GET", f"/api/v1/market-indicators/{market}/candles", {"interval": "1d", "count": count},
                           group="MARKET_INDICATOR_CHART", per_sec=4)["candles"]
        out = [num(r["closePrice"]) for r in reversed(rows)]
        cache[market] = (time.time(), out)
        return out

    # ------------------------------------------------------------ 장 운영 · 환율
    def calendar(self, market: str) -> dict:
        hit = self._cal.get(market)
        if hit and time.time() - hit[0] < 600:
            return hit[1]
        d = self.c.call("GET", f"/api/v1/market-calendar/{market}", group="MARKET_INFO", per_sec=2)
        self._cal[market] = (time.time(), d)
        return d

    def is_open_day(self) -> bool:
        return bool((self.calendar("KR").get("today") or {}).get("integrated"))

    def fx_rate(self) -> float:
        """1달러 = ? 원 (토스 매수 환율, 1분 캐시)."""
        if self._fx[1] and time.time() - self._fx[1] < 60:
            return self._fx[0]
        d = self.c.call("GET", "/api/v1/exchange-rate", {"baseCurrency": "USD", "quoteCurrency": "KRW"},
                        group="MARKET_INFO", per_sec=2)
        self._fx = (num(d.get("rate")) or num(d.get("midRate")), time.time())
        return self._fx[0]


# ---------------------------------------------------------------- 실주문
REJECTED_HTTP = (400, 401, 403, 404, 422, 429)
TERMINAL = {"FILLED", "CANCELED", "REJECTED"}
OPEN = {"PENDING", "PARTIAL_FILLED", "PENDING_REPLACE", "PENDING_CANCEL"}


class TossBroker:
    """실제 토스증권 계좌로 주문.

    매수 = 지정가 (30초 안에 안 되면 남은 물량 취소)
    매수 체결 즉시 → 토스 서버에 OCO 조건주문(익절 지정가 ↔ 손절)을 걸어둔다. PC가 꺼져도 손절·익절은 토스가 처리.
    조건주문 등록이 실패하면 그 종목은 봇이 가격을 보고 직접(시장가) 처리한다 (guard='local').
    """
    real = True

    def __init__(self, client: TossClient, market: TossMarket, sleep=time.sleep, order_file: Path = None):
        self.c, self.m = client, market
        self.sleep = sleep
        self._fees = None
        self.order_file = order_file
        self.pending = json.loads(order_file.read_text(encoding="utf-8")) if order_file and order_file.exists() else {}

    def _save_pending(self):
        if self.order_file:
            tmp = self.order_file.with_suffix(".tmp")
            tmp.write_text(json.dumps(self.pending), encoding="utf-8")
            tmp.replace(self.order_file)

    # ---- 계좌
    def cash(self, market: str = "KR") -> float:
        cur = "KRW" if market == "KR" else "USD"
        d = self.c.call("GET", "/api/v1/buying-power", {"currency": cur}, account=True, group="ORDER_INFO", per_sec=2)
        return num(d.get("cashBuyingPower"))

    def holdings(self, market: str = None) -> Dict[str, float]:
        d = self.c.call("GET", "/api/v1/holdings", account=True, group="ASSET", per_sec=4)
        return {i["symbol"]: num(i["quantity"]) for i in d.get("items", [])
                if market is None or i.get("marketCountry") == market}

    def positions(self, market: str = None) -> Dict[str, dict]:
        """실제 보유 {종목: {qty, avg, name, price}}."""
        d = self.c.call("GET", "/api/v1/holdings", account=True, group="ASSET", per_sec=4)
        return {i["symbol"]: {"qty": num(i["quantity"]), "avg": num(i.get("averagePurchasePrice")),
                              "name": i.get("name") or i["symbol"], "price": num(i.get("lastPrice"))}
                for i in d.get("items", []) if market is None or i.get("marketCountry") == market}

    def open_conditionals(self, symbol: str = None) -> List[dict]:
        """토스 서버에 걸려 있는(진행 중) 조건주문 전체."""
        out, cursor = [], None
        for _ in range(20):
            params = {"status": "OPEN", "limit": 100}
            if symbol:
                params["symbol"] = symbol
            if cursor:
                params["cursor"] = cursor
            d = self.c.call("GET", "/api/v1/conditional-orders", params, account=True,
                            group="CONDITIONAL_ORDER_HISTORY", per_sec=8)
            for r in d.get("conditionalOrders") or []:
                legs_ = [r.get("first") or {}, r.get("second") or {}]
                out.append({"id": r["conditionalOrderId"], "symbol": r.get("symbol"), "type": r.get("type"),
                            "status": r.get("status"), "qty": int(num(r.get("quantity"))),
                            "triggers": sorted(num(x.get("triggerPrice")) for x in legs_ if x.get("triggerPrice")),
                            "sell": all(x.get("orderSide") == "SELL" for x in legs_ if x),
                            "expire": r.get("expireDate")})
            cursor = d.get("nextCursor")
            if not d.get("hasNext") or not cursor:
                break
        return out

    def cancel_conditional(self, cid: str) -> None:
        try:
            self.c.call("DELETE", f"/api/v1/conditional-orders/{cid}", account=True, group="CONDITIONAL_ORDER", per_sec=4)
        except TossError as e:
            if e.status != 404 and e.code not in ("404", "conditional-order-not-found"):
                raise

    def fee_rates(self) -> Dict[str, float]:
        if self._fees is None:
            try:
                rows = self.c.call("GET", "/api/v1/commissions", account=True, group="ORDER_INFO", per_sec=2)
                self._fees = {r["marketCountry"]: float(r["commissionRate"]) for r in rows
                              if r.get("commissionRate") is not None}
            except Exception:
                return {}
        return self._fees

    # ---- 일반 주문
    def _execute(self, body: dict, wait_sec: int) -> Optional[Fill]:
        symbol = body["symbol"]
        if symbol in self.pending:
            raise TossError(f"{symbol} 이전 주문 확인 필요 ({self.pending[symbol]})")
        self.pending[symbol] = body["clientOrderId"] = "kb-" + uuid.uuid4().hex[:24]
        self._save_pending()
        try:
            oid = self.c.call("POST", "/api/v1/orders", body=body, account=True, group="ORDER", per_sec=5)["orderId"]
        except TossError as e:
            if e.status in REJECTED_HTTP:
                del self.pending[symbol]
                self._save_pending()
            raise
        self.pending[symbol] = oid
        self._save_pending()
        d = self._finish(oid, wait_sec)
        if d["status"] not in TERMINAL:
            raise TossError(f"{symbol} 주문 {oid} 미확정 ({d['status']}). 잔량 중복 주문 중단")
        fill = self._fill(d, body["side"])
        if fill and self.order_file:
            return fill
        del self.pending[symbol]
        self._save_pending()
        return fill

    def confirm_fill_recorded(self, fill: Fill):
        if self.pending.get(fill.code) == fill.order_id:
            del self.pending[fill.code]
            self._save_pending()

    def _detail(self, order_id: str) -> dict:
        return self.c.call("GET", f"/api/v1/orders/{order_id}", account=True, group="ORDER_HISTORY", per_sec=4)

    def _cancel(self, order_id: str) -> None:
        try:
            self.c.call("POST", f"/api/v1/orders/{order_id}/cancel", body={}, account=True, group="ORDER", per_sec=5)
        except TossError:
            pass

    def _wait(self, order_id: str, seconds: int) -> dict:
        end = time.time() + seconds
        d = self._detail(order_id)
        while time.time() < end and d["status"] in OPEN:
            self.sleep(2)
            d = self._detail(order_id)
        return d

    @staticmethod
    def _fill(d: dict, side: str) -> Optional[Fill]:
        ex = d.get("execution") or {}
        qty = int(num(ex.get("filledQuantity")))
        if qty <= 0:
            return None
        price = num(ex.get("averageFilledPrice"))
        cost = num(ex.get("commission")) + num(ex.get("tax"))
        amount = num(ex.get("filledAmount")) or price * qty
        net = amount + cost if side == "BUY" else amount - cost
        return Fill(side, d["symbol"], qty, price, cost, net, d.get("orderId", ""), market_of(d["symbol"]))

    def _finish(self, oid: str, wait_sec: int) -> dict:
        """체결을 기다리고, 시간 안에 다 안 되면 남은 물량은 취소 (중복 주문 방지)."""
        d = self._wait(oid, wait_sec)
        if d["status"] in ("PENDING", "PARTIAL_FILLED"):
            self._cancel(oid)
        if d["status"] not in TERMINAL:
            d = self._wait(oid, 5)
        return d

    def buy(self, code: str, qty: int, limit_price: float, wait_sec: int = 30) -> Optional[Fill]:
        mk = market_of(code)
        return self._execute({"symbol": code, "side": "BUY", "orderType": "LIMIT",
                              "quantity": str(int(qty)), "price": px_str(mk, limit_price)}, wait_sec)

    def sell(self, code: str, qty: int, wait_sec: int = 30, limit: float = None) -> Optional[Fill]:
        """limit 을 주면 지정가 (정규장 밖은 시장가가 안 됨), 없으면 시장가."""
        body = {"symbol": code, "side": "SELL", "orderType": "MARKET", "quantity": str(int(qty))}
        if limit:
            body.update(orderType="LIMIT", price=px_str(market_of(code), limit))
        return self._execute(body, wait_sec)

    # ---- 서버 조건주문 (자동 손절·익절)
    def protect(self, pos: Position, slip: float, expire_days: int = 1) -> bool:
        """현재 보유 수량에 맞춰 OCO 를 건다. 실패하면 False (→ 봇이 직접 감시)."""
        mk = pos.market
        if pos.code in self.pending:
            raise TossError(f"{pos.code} 일반 주문 확인 후 보호 수량 재계산 필요")
        expiry = now_kst().date() + timedelta(days=expire_days)
        if pos.carry_until_day:
            # 미국 현지 거래일의 마감은 한국에서 다음 달력일이다.
            expiry = max(expiry, datetime.fromisoformat(pos.carry_until_day).date() + timedelta(days=2))
        exp = expiry.isoformat()
        sl = stop_limit(pos, slip)
        made = []
        try:
            for leg in legs(pos):
                body = {"symbol": pos.code, "type": "OCO", "quantity": str(int(leg["qty"])), "orderType": "LIMIT",
                        "expireDate": exp, "clientOrderId": "kb-" + uuid.uuid4().hex[:24],
                        "first": {"orderSide": "SELL", "triggerPrice": px_str(mk, leg["price"]),
                                  "orderPrice": px_str(mk, leg["price"])},
                        "second": {"orderSide": "SELL", "triggerPrice": px_str(mk, pos.stop),
                                   "orderPrice": px_str(mk, sl)}}
                self.pending[pos.code] = body["clientOrderId"]
                self._save_pending()
                r = self.c.call("POST", "/api/v1/conditional-orders", body=body, account=True,
                                group="CONDITIONAL_ORDER", per_sec=4)
                made.append({"id": r["conditionalOrderId"], "qty": int(leg["qty"]), "tp": leg["tp"]})
                pos.orders = made
                del self.pending[pos.code]
                self._save_pending()
        except TossError as e:
            if e.status not in REJECTED_HTTP:
                raise
            self.pending.pop(pos.code, None)
            self._save_pending()
            self.unprotect(pos)
            pos.guard = "local"
            pos.reason = (pos.reason + f" | 조건주문 실패: {e}")[-300:]
            return False
        pos.orders, pos.guard = made, "server"
        return True

    def unprotect(self, pos: Position) -> None:
        if pos.code in self.pending:
            raise TossError(f"{pos.code} 일반 주문 확인 필요")
        for g in list(pos.orders):
            if g.get("triggered") and g["triggered"] not in pos.seen:
                raise TossError(f"{pos.code} 발동된 주문의 체결 확인 대기")
            try:
                co = self._co(g["id"])
            except TossError as e:
                if (e.status == 404 or e.code == "conditional-order-not-found") and not g.get("triggered"):
                    pos.orders.remove(g)
                    continue
                raise
            triggered = [(co.get(leg) or {}).get("triggeredOrderId") for leg in ("first", "second")]
            if any(oid and oid not in pos.seen for oid in triggered):
                raise TossError(f"{pos.code} 발동된 주문의 체결 확인 대기")
            if co.get("status") in ("CANCELED", "CANCELLED", "COMPLETED", "EXPIRED"):
                pos.orders.remove(g)
                continue
            self.cancel_conditional(g["id"])
            try:
                final = self._co(g["id"])
            except TossError as e:
                if e.status != 404 and e.code != "conditional-order-not-found":
                    raise
            else:
                if any((final.get(leg) or {}).get("triggeredOrderId") not in (None, "", *pos.seen)
                       for leg in ("first", "second")):
                    raise TossError(f"{pos.code} 조건주문 취소 중 체결 확인 대기")
                if final.get("status") not in ("CANCELED", "CANCELLED", "COMPLETED", "EXPIRED"):
                    raise TossError(f"{pos.code} 조건주문 취소 확정 대기")
            pos.orders.remove(g)

    def _co(self, cid: str) -> dict:
        return self.c.call("GET", f"/api/v1/conditional-orders/{cid}", account=True,
                           group="CONDITIONAL_ORDER_HISTORY", per_sec=8)

    def poll_exits(self, pos: Position, price: float, scfg=None, stale_stop_sec: int = 20,
                   stale_tp_sec: int = 90) -> Tuple[List[Exit], bool]:
        """서버 조건주문이 체결됐는지 확인. (체결분 Exit 목록, 남은 물량을 다시 보호해야 하는지)
        - 손절 지정가가 20초 넘게 안 팔리면(급락으로 가격이 지나감) 취소하고 시장가로 판다.
        - 익절 지정가가 일부만 체결되고 가격이 내려오면 남은 물량은 취소하고 다시 보호한다.
        """
        out: List[Exit] = []
        need_reprotect = False
        for g in list(pos.orders):
            try:
                d = self._co(g["id"])
            except TossError as e:
                if not (e.status == 404 or e.code == "conditional-order-not-found"):
                    continue
                if not g.get("triggered"):
                    pos.orders.remove(g)
                    need_reprotect = True
                    continue
                d = {g["triggered_leg"]: {"triggeredOrderId": g["triggered"]}}
            done_group = False
            pending_leg = False
            for leg_name, leg in (("tp", d.get("first") or {}), ("stop", d.get("second") or {})):
                oid = leg.get("triggeredOrderId")
                if not oid or oid in pos.seen:
                    continue
                g["triggered"], g["triggered_leg"] = oid, "second" if leg_name == "stop" else "first"
                try:
                    od = self._detail(oid)
                except (TossError, OSError):
                    pending_leg = True
                    continue
                kind = "STOP" if leg_name == "stop" else ("TP1" if g["tp"] == "tp1" else "TP2")
                filled = int(num((od.get("execution") or {}).get("filledQuantity")))
                age = (now_kst() - _ts(od["orderedAt"])).total_seconds() if od.get("orderedAt") else 0
                stuck_stop = g.get("stop_cancel") == oid
                if od["status"] not in TERMINAL:
                    stuck_stop = leg_name == "stop" and age > stale_stop_sec
                    stuck_tp = leg_name == "tp" and age > stale_tp_sec and price < num(od.get("price")) * 0.995
                    if not (stuck_stop or stuck_tp):
                        pending_leg = True
                        continue
                    if stuck_stop:
                        g["stop_cancel"] = oid
                    if od["status"] in ("PENDING", "PARTIAL_FILLED"):
                        self._cancel(oid)
                    try:
                        od = self._detail(oid)
                    except (TossError, OSError):
                        pending_leg = True
                        continue
                    if od["status"] not in TERMINAL:
                        pending_leg = True
                        continue
                pos.seen.append(oid)
                f = self._fill(od, "SELL")
                if f:
                    out.append(Exit(kind, f))
                rest = g["qty"] - (f.qty if f else 0)
                if stuck_stop and rest > 0:          # 손절은 반드시 끝낸다 → 시장가
                    try:
                        mf = self.sell(pos.code, rest)
                    except (OSError, TossError) as e:
                        print(f"손절 잔량 {pos.code} {rest}주 주문 확인 필요: {e}", flush=True)
                        mf = None
                    if mf:
                        out.append(Exit("STOP", mf))
                    if not mf or mf.qty < rest:
                        need_reprotect = True
                elif rest > 0:
                    need_reprotect = True
                done_group = True
            if pending_leg:
                continue
            if done_group or d.get("status") in ("COMPLETED", "EXPIRED"):
                if g in pos.orders:
                    pos.orders.remove(g)
                if d.get("status") == "EXPIRED":
                    need_reprotect = True
        return out, need_reprotect or (pos.qty > 0 and not pos.orders)
