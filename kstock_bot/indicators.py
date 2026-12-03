from datetime import timedelta
from typing import Dict, List, Sequence

from .models import Candle


def sma(values: Sequence[float], n: int) -> float:
    if len(values) < n:
        raise ValueError(f"need {n} values, got {len(values)}")
    return sum(values[-n:]) / n


def vwap(candles: Sequence[Candle]) -> float:
    vol = sum(c.volume for c in candles)
    if vol <= 0:
        return candles[-1].close
    return sum((c.high + c.low + c.close) / 3 * c.volume for c in candles) / vol


def atr(candles: Sequence[Candle], n: int = 14) -> float:
    trs = []
    for prev, cur in zip(candles[:-1], candles[1:]):
        trs.append(max(cur.high - cur.low, abs(cur.high - prev.close), abs(cur.low - prev.close)))
    if not trs:
        return candles[-1].high - candles[-1].low
    return sum(trs[-n:]) / min(n, len(trs))


def close_location(high: float, low: float, close: float) -> float:
    """0 = 저가 마감, 1 = 고가 마감."""
    if high <= low:
        return 0.5
    return (close - low) / (high - low)


def tick_size(price: float) -> int:
    """KRX 호가단위 (2023년 이후 코스피·코스닥 공통)."""
    if price < 2_000:
        return 1
    if price < 5_000:
        return 5
    if price < 20_000:
        return 10
    if price < 50_000:
        return 50
    if price < 200_000:
        return 100
    if price < 500_000:
        return 500
    return 1_000


def floor_tick(price: float) -> int:
    t = tick_size(price)
    return int(price // t * t)


def ceil_tick(price: float) -> int:
    t = tick_size(price)
    return int(-(-price // t) * t)


def aggregate(minutes: Sequence[Candle], n: int) -> List[Candle]:
    """1분봉 → n분봉 (09:00부터 n분 단위로 묶음, 정규장 이전 봉은 제외)."""
    buckets: Dict = {}
    for c in minutes:
        if c.ts.hour < 9:
            continue
        mins = (c.ts.hour - 9) * 60 + c.ts.minute
        key = c.ts.replace(hour=9, minute=0, second=0) + timedelta(minutes=mins // n * n)
        buckets.setdefault(key, []).append(c)
    out = []
    for k in sorted(buckets):
        b = buckets[k]
        out.append(Candle(k, b[0].open, max(x.high for x in b), min(x.low for x in b), b[-1].close,
                          sum(x.volume for x in b)))
    return out
