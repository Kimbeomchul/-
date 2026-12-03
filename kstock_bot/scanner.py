"""분봉 신호 스캐너 — AI 없이 1분마다 후보 종목의 1분봉을 훑어서 '지금 움직이는' 종목을 찾는다.

신호가 뜨면 봇이 정기 판단(15분)을 기다리지 않고 바로 Claude 에게 그 종목만 빠르게 확인시킨다.
신호 (최근 3개 봉 기준, 둘 중 하나 + 공통 조건):
  돌파      : 종가가 직전 20개 봉 고점을 넘음
  VWAP 재돌파: 직전엔 VWAP 아래였는데 지금 VWAP 위
  공통      : 최근 3개 봉 거래량이 직전 20개 봉 평균의 2.5배 이상, 마지막 봉이 양봉,
              최근 3개 봉 상승폭이 너무 크지 않음 (이미 급하게 뜬 꼭대기 추격 방지)
"""
from typing import List, Optional

from .models import Candle

LOOKBACK = 20
RECENT = 3


def scan_bars(bars: List[Candle], vol_mult: float = 2.5, max_jump: float = 0.04) -> Optional[str]:
    if len(bars) < LOOKBACK + RECENT:
        return None
    base, recent = bars[-(LOOKBACK + RECENT):-RECENT], bars[-RECENT:]
    avg_vol = sum(c.volume for c in base) / len(base)
    if avg_vol <= 0:
        return None
    vol_x = (sum(c.volume for c in recent) / len(recent)) / avg_vol
    last = recent[-1]
    if vol_x < vol_mult or last.close <= last.open:
        return None
    jump = last.close / base[-1].close - 1
    if jump > max_jump:
        return None
    pv = sum(c.close * c.volume for c in bars[-(LOOKBACK + RECENT):])
    vv = sum(c.volume for c in bars[-(LOOKBACK + RECENT):])
    vwap = pv / vv if vv else 0
    hi = max(c.high for c in base)
    if last.close > hi:
        return f"거래량 {vol_x:.1f}배 + 직전 {LOOKBACK}분 고점 돌파 ({jump:+.1%})"
    if vwap and recent[0].open < vwap < last.close:
        return f"거래량 {vol_x:.1f}배 + VWAP 재돌파 ({jump:+.1%})"
    return None
