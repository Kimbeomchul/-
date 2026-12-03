"""데모(가짜) 시세. 토스 키 없이 봇 하루 흐름(국장 낮 + 미장 밤)을 보여주거나 테스트할 때 쓴다.

실제 시세·주문은 toss.py (TossMarket / TossBroker), 가상 체결은 broker.py (PaperBroker).
TossMarket 과 같은 메서드를 갖고 있고, 시각은 clock() 이 알려주는 '지금'까지의 분봉만 보여준다.
"""
import math
import random
from datetime import date, datetime, timedelta
from typing import Callable, Dict, List, Optional

from .models import Candle, StockInfo
from .net import now_kst
from .px import ceil_px, floor_px, market_of

# (코드, 이름, 시장, 기준가, 발행주식수, 분당 거래량, 장중 흐름)
#   흐름: [(분 수, 분당 등락률)] 순서대로. 나머지 시간은 작은 무작위 흔들림
KR_STOCKS = [
    ("900001", "데모로봇", "KOSDAQ", 23_000, 40e6, 9_000, [(30, 0.0004), (35, 0.0008), (40, -0.0009)]),
    ("900002", "데모전자", "KOSPI", 61_000, 300e6, 6_000, []),
    ("900003", "데모반도체", "KOSPI", 145_000, 120e6, 2_500, [(75, 0.0), (60, 0.0005), (60, 0.0006)]),
    ("900004", "데모바이오", "KOSDAQ", 8_200, 60e6, 20_000, [(30, 0.004)]),
    ("900005", "데모조선", "KOSPI", 38_500, 80e6, 4_000, [(120, -0.0003)]),
    ("900006", "데모방산", "KOSPI", 92_000, 50e6, 2_000, []),
]
US_STOCKS = [
    ("DMOA", "Demo Robotics", "NASDAQ", 12.40, 900e6, 60_000, [(45, 0.0002), (60, 0.0006)]),
    ("DMOB", "Demo Bio", "NASDAQ", 6.80, 30e6, 110_000, [(15, 0.003), (25, -0.0015)]),
    ("DMOC", "Demo Cloud", "NYSE", 48.10, 2.5e9, 25_000, []),
    ("DMOD", "Demo Mining", "NYSE", 3.15, 150e6, 200_000, [(60, 0.001)]),
]


class DemoMarket:
    name = "데모(가짜 데이터)"

    def __init__(self, day: date = None, seed: int = 7, clock: Callable[[], datetime] = None):
        self.clock = clock or now_kst
        self.day = day or self.clock().date()
        self.rng = random.Random(seed)
        self.info: Dict[str, dict] = {}
        self._daily: Dict[str, List[Candle]] = {}
        self._mins: Dict[str, List[Candle]] = {}
        for code, name, mk, base, shares, vol, script in KR_STOCKS + US_STOCKS:
            self.info[code] = {"name": name, "market": mk, "type": "STOCK", "shares": shares, "leverage": None,
                               "suspended": False, "liquidation": False}
            hist = self._history(base, vol * 390)
            self._daily[code] = hist
            open_at, close_at = self.session_times(market_of(code))
            self._mins[code] = self._intraday(hist[-1].close, open_at, close_at, vol, script)

    # ------------------------------------------------------------ 가짜 데이터 만들기
    def session_times(self, market: str) -> tuple:
        d = datetime.combine(self.day, datetime.min.time())
        if market == "KR":
            return d.replace(hour=9), d.replace(hour=15, minute=30)
        o = d.replace(hour=23, minute=30)
        return o, o + timedelta(hours=6, minutes=30)

    def _history(self, base: float, vol: float) -> List[Candle]:
        out, price = [], base / (1 + self.rng.uniform(0.0, 0.06))
        days = [self.day - timedelta(days=i) for i in range(90, 0, -1)]
        for d in [d for d in days if d.weekday() < 5][-60:]:
            o = price
            c = o * (1 + 0.001 + self.rng.gauss(0, 0.015))
            h, l = max(o, c) * (1 + abs(self.rng.gauss(0, 0.006))), min(o, c) * (1 - abs(self.rng.gauss(0, 0.006)))
            out.append(Candle(datetime.combine(d, datetime.min.time()), o, h, l, c, vol * self.rng.uniform(0.6, 1.4)))
            price = c
        k = base / out[-1].close                                    # 어제 종가 = 기준가
        return [Candle(c.ts, c.open * k, c.high * k, c.low * k, c.close * k, c.volume) for c in out]

    def _intraday(self, prev: float, open_at: datetime, close_at: datetime, vol: float, script) -> List[Candle]:
        n = int((close_at - open_at).total_seconds() // 60)
        drift = [r for m, r in script for _ in range(m)]
        price, out = prev * (1 + self.rng.gauss(0.002, 0.003)), []
        for i in range(n):
            o = price
            c = o * (1 + (drift[i] if i < len(drift) else 0.0) + self.rng.gauss(0, 0.0006))
            h, l = max(o, c) * (1 + abs(self.rng.gauss(0, 0.0004))), min(o, c) * (1 - abs(self.rng.gauss(0, 0.0004)))
            v = vol * (2.5 if i < 30 else 1.0) * self.rng.uniform(0.6, 1.4)
            out.append(Candle(open_at + timedelta(minutes=i), o, h, l, c, v))
            price = c
        return out

    def _seen(self, code: str) -> List[Candle]:
        """지금까지 완성된 1분봉 (가격은 실제처럼 호가 단위로 반올림)."""
        now = self.clock()
        mk = market_of(code)

        def t(p):
            lo, hi = floor_px(mk, p), ceil_px(mk, p)
            return lo if p - lo <= hi - p else hi
        return [Candle(c.ts, t(c.open), t(c.high), t(c.low), t(c.close), c.volume)
                for c in self._mins[code] if c.ts + timedelta(minutes=1) <= now]

    def _today_bar(self, code: str) -> Optional[Candle]:
        b = self._seen(code)
        if not b:
            return None
        return Candle(b[0].ts.replace(hour=0, minute=0), b[0].open, max(c.high for c in b), min(c.low for c in b),
                      b[-1].close, sum(c.volume for c in b))

    # ------------------------------------------------------------ TossMarket 과 같은 메서드
    def universe(self) -> List[StockInfo]:
        return [StockInfo(c, v["name"], v["market"]) for c, v in self.info.items() if market_of(c) == "KR"]

    def stock_info(self, symbols: List[str]) -> Dict[str, dict]:
        return {s: dict(self.info[s]) for s in symbols if s in self.info}

    def names(self, symbols: List[str]) -> Dict[str, str]:
        return {s: self.info[s]["name"] for s in symbols if s in self.info}

    def is_tradable_now(self, code: str) -> bool:
        return True

    def warnings(self, code: str) -> List[str]:
        return []

    def daily(self, symbol: str, count: int = 100) -> List[Candle]:
        t = self._today_bar(symbol)
        return (self._daily[symbol] + ([t] if t else []))[-count:]

    def daily_candles(self, code: str, count: int = 80) -> List[Candle]:
        return self._daily[code][-count:]

    def prev_close(self, symbol: str) -> float:
        return self._daily[symbol][-1].close

    def minutes(self, symbol: str, count: int = 120) -> List[Candle]:
        return self._seen(symbol)[-count:]

    def minute_raw(self, code: str, day: str = None, **kw) -> List[Candle]:
        return self._seen(code)

    def intraday_candles(self, code: str, minutes: int = 5) -> List[Candle]:
        from .indicators import aggregate
        return aggregate(self._seen(code), minutes)

    def last_price(self, code: str) -> float:
        b = self._seen(code)
        return b[-1].close if b else self._daily[code][-1].close

    def last_prices(self, codes: List[str]) -> Dict[str, float]:
        return {c: self.last_price(c) for c in codes if c in self.info}

    def orderbook(self, symbol: str, depth: int = 5) -> dict:
        p = self.last_price(symbol)
        mk = market_of(symbol)
        step = (floor_px(mk, p * 1.0005) - floor_px(mk, p)) if mk == "KR" else 0.01
        step = step or (1 if mk == "KR" else 0.01)
        bid = floor_px(mk, p)
        ask = bid + step
        mid = (bid + ask) / 2
        return {"bid": bid, "ask": ask, "spread_pct": round((ask - bid) / mid, 5),
                "bids": [(round(bid - i * step, 4), 1000) for i in range(depth)],
                "asks": [(round(ask + i * step, 4), 1000) for i in range(depth)]}

    def rankings(self, market: str, kind: str = "MARKET_TRADING_AMOUNT", duration: str = "realtime",
                 count: int = 30, exclude_caution: bool = True) -> List[dict]:
        rows = []
        for code in self.info:
            if market_of(code) != market:
                continue
            t = self._today_bar(code)
            p, pc = self.last_price(code), self.prev_close(code)
            rows.append({"symbol": code, "price": round(p, 4), "base": round(pc, 4), "change": round(p / pc - 1, 4),
                         "volume": t.volume if t else 0.0, "amount": round(t.volume * p) if t else 0.0})
        key = {"MARKET_TRADING_AMOUNT": lambda r: -r["amount"], "MARKET_TRADING_VOLUME": lambda r: -r["volume"],
               "TOP_GAINERS": lambda r: -r["change"], "TOP_LOSERS": lambda r: r["change"]}[kind]
        rows.sort(key=key)
        for i, r in enumerate(rows, 1):
            r["rank"] = i
        return rows[:count]

    def flows(self, code: str, days: int = 5) -> List[dict]:
        r = random.Random(code)
        out = []
        for c in reversed(self._daily[code][-days:]):
            out.append({"date": c.ts.date().isoformat(), "foreign": round(r.gauss(0, 50_000)),
                        "institution": round(r.gauss(0, 30_000)), "individual": round(r.gauss(0, 60_000))})
        return out

    def market_flows(self, index: str) -> dict:
        return {"date": self.day.isoformat(), "foreign": 182e8 if index == "KOSPI" else -35e8,
                "institution": -64e8 if index == "KOSPI" else 12e8, "individual": -118e8 if index == "KOSPI" else 23e8}

    def flow_rankings(self, count: int = 15) -> dict:
        at = self.clock().isoformat(timespec="minutes")
        return {"foreigner": {"buy": [("900001", 182e8), ("900003", 95e8)], "sell": [("900005", 41e8)], "at": at},
                "institution": {"buy": [("900003", 77e8)], "sell": [("900002", 20e8)], "at": at},
                "individual": {"buy": [("900005", 50e8)], "sell": [("900001", 120e8)], "at": at}}

    def index_change(self, market: str) -> float:
        return {"KOSPI": -0.004, "KOSDAQ": 0.003}.get(market, 0.0)

    def calendar(self, market: str) -> dict:
        """토스 장 운영 정보와 같은 모양 (오늘 = 데모 날짜, 앞뒤 날은 장 없음)."""
        o, c = self.session_times(market)
        iso = lambda t: t.isoformat() + "+09:00"
        reg = {"startTime": iso(o), "endTime": iso(c)}
        today = {"date": self.day.isoformat(), **({"integrated": {"regularMarket": reg}} if market == "KR"
                                                  else {"regularMarket": reg})}
        return {"today": today}

    def is_open_day(self) -> bool:
        return True

    def fx_rate(self) -> float:
        return 1400.0
