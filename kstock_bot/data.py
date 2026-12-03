"""시세·주문 인터페이스와 데모(가짜 데이터) 구현.

실제 시세·주문은 toss.py (TossMarket / TossBroker), 가상 체결은 broker.py (PaperBroker).
"""
import math
import random
from datetime import datetime, timedelta
from typing import Dict, List, Protocol

from .models import Candle, StockInfo


class MarketData(Protocol):
    name: str
    def universe(self) -> List[StockInfo]: ...
    def daily_candles(self, code: str, count: int = 80) -> List[Candle]: ...    # 과거→최근, 어제까지
    def minute_raw(self, code: str, day: str = None) -> List[Candle]: ...       # 1분봉
    def intraday_candles(self, code: str, minutes: int = 5) -> List[Candle]: ...  # 오늘 n분봉
    def index_change(self, market: str) -> float: ...                           # 오늘 지수 등락률
    def last_prices(self, codes: List[str]) -> Dict[str, float]: ...
    def last_price(self, code: str) -> float: ...


# ---------------------------------------------------------------- 데모
class DemoMarket:
    """가짜 종목/시세. 신호 메시지 형태와 스케줄 동작을 확인하는 용도."""

    NAMES = ["데모전자", "데모바이오", "데모화학", "데모은행", "데모로봇", "데모게임",
             "데모반도체", "데모조선", "데모방산", "데모건설"]

    def __init__(self, seed: int = 7, now: datetime = None):
        self.rng = random.Random(seed)
        self.now = now or datetime.now()
        self._daily, self._intra = {}, {}
        for i, name in enumerate(self.NAMES):
            code = f"9{i:05d}"
            base = self.rng.choice([8_000, 23_000, 61_000, 145_000])
            self._daily[code] = self._make_daily(base)
            self._intra[code] = self._make_intraday(self._daily[code][-1])

    def _make_daily(self, base: float) -> List[Candle]:
        out, price, drift = [], base, self.rng.uniform(-0.001, 0.004)
        start = self.now - timedelta(days=120)
        for d in range(80):
            o = price
            c = max(1000, o * (1 + drift + self.rng.gauss(0, 0.018)))
            h, l = max(o, c) * (1 + abs(self.rng.gauss(0, 0.008))), min(o, c) * (1 - abs(self.rng.gauss(0, 0.008)))
            vol = self.rng.uniform(4e5, 3e6) * (60_000 / base)
            out.append(Candle(start + timedelta(days=d), o, h, l, c, vol))
            price = c
        return out

    def _make_intraday(self, prev: Candle) -> List[Candle]:
        open_t = self.now.replace(hour=9, minute=0, second=0, microsecond=0)
        n = max(0, min(78, int((self.now - open_t).total_seconds() // 300)))
        price = prev.close * (1 + self.rng.gauss(0.004, 0.01))
        out = []
        for i in range(n):
            o = price
            c = o * (1 + self.rng.gauss(0.0006, 0.004) + 0.003 * math.sin(i / 5))
            h, l = max(o, c) * 1.002, min(o, c) * 0.998
            out.append(Candle(open_t + timedelta(minutes=5 * i), o, h, l, c, prev.volume / 40))
            price = c
        return out

    def universe(self) -> List[StockInfo]:
        return [StockInfo(code, self.NAMES[i]) for i, code in enumerate(self._daily)]

    def daily_candles(self, code: str, count: int = 80) -> List[Candle]:
        return self._daily[code][-count:]

    name = "데모(가짜 데이터)"

    def minute_raw(self, code: str, day: str = None) -> List[Candle]:
        return self._intra[code]

    def intraday_candles(self, code: str, minutes: int = 5) -> List[Candle]:
        return self._intra[code]

    def is_tradable_now(self, code: str) -> bool:
        return True

    def last_prices(self, codes: List[str]) -> Dict[str, float]:
        return {c: self.last_price(c) for c in codes}

    def index_change(self, market: str) -> float:
        return -0.009

    def last_price(self, code: str) -> float:
        c = self._intra[code]
        return c[-1].close if c else self._daily[code][-1].close
