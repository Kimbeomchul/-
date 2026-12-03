"""시장별 가격 단위.

- 국장: KRX 호가단위 (원, 정수)
- 미장: $1 이상은 센트(소수 2자리), $1 미만은 소수 4자리 (토스 주문 규칙)
"""
import math

from .indicators import ceil_tick, floor_tick


def _us_step(p: float) -> float:
    return 0.01 if p >= 1 else 0.0001


def floor_px(market: str, p: float) -> float:
    if market == "KR":
        return floor_tick(p)
    s = _us_step(p)
    return round(math.floor(round(p / s, 6)) * s, 4)


def ceil_px(market: str, p: float) -> float:
    if market == "KR":
        return ceil_tick(p)
    s = _us_step(p)
    return round(math.ceil(round(p / s, 6)) * s, 4)


def px_str(market: str, p: float) -> str:
    """주문 API에 넣는 문자열."""
    if market == "KR":
        return str(int(round(p)))
    return f"{p:.2f}" if p >= 1 else f"{p:.4f}"


def fmt(market: str, p: float) -> str:
    """사람이 읽는 표시."""
    if market == "KR":
        return f"{p:,.0f}원"
    return f"${p:,.2f}" if p >= 1 else f"${p:.4f}"


def money(currency: str, x: float, sign: bool = False) -> str:
    if currency == "KRW":
        return f"{x:+,.0f}원" if sign else f"{x:,.0f}원"
    return f"{'+' if sign and x >= 0 else ''}{'-' if x < 0 else ''}${abs(x):,.2f}"


def currency_of(market: str) -> str:
    return "KRW" if market == "KR" else "USD"


def market_of(symbol: str) -> str:
    """6자리 종목코드(숫자 또는 영숫자 섞임, 숫자로 시작) = 국장, 그 외 영문 티커 = 미장."""
    s = symbol.strip()
    return "KR" if len(s) == 6 and s[0].isdigit() else "US"
