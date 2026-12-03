"""종목 선별 · 진입 신호 · 보유 종목 관리 · 스윙 전환 판단.

모든 함수는 데이터만 받아서 판단만 한다 (네트워크·주문 없음) → 테스트 가능.
"""
from typing import List, Optional, Sequence

from .config import Config
from .indicators import atr, ceil_tick, close_location, floor_tick, sma, vwap
from .models import Candle, Decision, Position, Signal, StockInfo, WatchItem
from .risk import position_size


# ---------------------------------------------------------------- 장전 선별
def screen_daily(info: StockInfo, daily: Sequence[Candle], cfg: Config) -> Optional[WatchItem]:
    """전일까지의 일봉으로 '오늘 볼 만한 종목'인지 판단. daily는 과거→최근 순."""
    u = cfg.universe
    if not info.tradable or len(daily) < 60:
        return None
    closes = [c.close for c in daily]
    last, prev = daily[-1], daily[-2]
    if not (u.min_price <= last.close <= u.max_price):
        return None
    avg_value = sum(c.value for c in daily[-20:]) / 20
    if avg_value < u.min_avg_value:
        return None
    ma5, ma20, ma60 = sma(closes, 5), sma(closes, 20), sma(closes, 60)
    if not (last.close > ma20 > ma60):            # 정배열 상승 추세만
        return None
    if last.close / ma20 - 1 > u.max_extension:   # 너무 뜬 종목 제외
        return None
    chg = last.close / prev.close - 1
    if chg > u.max_prev_change or chg < -0.05:
        return None
    ret20 = last.close / closes[-21] - 1
    ret5 = last.close / closes[-6] - 1
    near_high = last.close / max(c.high for c in daily[-20:])
    score = ret20 + 0.5 * ret5 + 0.5 * near_high + (0.02 if last.close > ma5 else 0)
    return WatchItem(
        code=info.code, name=info.name, market=info.market, score=round(score, 4),
        prev_close=last.close, prev_high=last.high,
        avg_volume20=sum(c.volume for c in daily[-20:]) / 20,
    )


def build_watchlist(items: List[WatchItem], cfg: Config) -> List[WatchItem]:
    return sorted(items, key=lambda w: w.score, reverse=True)[: cfg.universe.watchlist_size]


# ---------------------------------------------------------------- 장중 진입 신호
def _session_fraction(n_candles: int, minutes: int) -> float:
    """장 시작 이후 경과 비율 (정규장 390분 기준)."""
    return min(1.0, max(n_candles * minutes, 1) / 390)


def intraday_signal(
    item: WatchItem,
    candles: Sequence[Candle],
    index_change: float,
    cfg: Config,
    capital_available: float,
    candle_minutes: int = 5,
) -> Optional[Signal]:
    """오늘 분봉(과거→최근)으로 데이트레이딩 진입 신호를 만든다. 조건 미달이면 None."""
    if len(candles) < 6 or index_change <= -0.01:   # 지수 -1% 이하 급락장에선 신규 진입 안 함
        return None
    price = candles[-1].close
    day_open = candles[0].open
    day_high = max(c.high for c in candles)
    vw = vwap(candles)
    today_chg = price / item.prev_close - 1
    if price <= vw or price < day_open:            # VWAP 위, 양봉일 때만
        return None
    if not (0 <= today_chg <= 0.08):               # 이미 8% 넘게 오른 종목은 추격 금지
        return None
    cum_vol = sum(c.volume for c in candles)
    pace = cum_vol / (item.avg_volume20 * _session_fraction(len(candles), candle_minutes))
    if pace < 1.2:                                  # 평소보다 거래량이 붙어야 함
        return None

    last = candles[-1]
    recent_low = min(c.low for c in candles[-6:])
    if vw < price <= vw * 1.015 and day_high >= price * 1.01 and last.close >= last.open:
        setup = "VWAP 눌림"
        entry_low = vw * 1.002
        raw_stop = min(vw * 0.99, recent_low)
        why = f"상승 후 VWAP({vw:,.0f}) 근처로 눌렸다가 반등"
    elif item.prev_high < price <= item.prev_high * 1.02:
        setup = "전일고가 돌파"
        entry_low = item.prev_high
        raw_stop = item.prev_high * 0.985
        why = f"전일 고가({item.prev_high:,.0f}) 돌파, 거래량 평소의 {pace:.1f}배"
    else:
        return None

    r = cfg.risk
    entry_high = floor_tick(price * 1.005)
    entry_low = min(floor_tick(entry_low), entry_high)
    stop_pct = (entry_high - raw_stop) / entry_high
    stop_pct = min(max(stop_pct, r.min_stop_pct), r.max_stop_pct)
    stop = ceil_tick(entry_high * (1 - stop_pct))   # 올림 → 손절폭이 최대치를 넘지 않음
    risk_per_share = entry_high - stop
    tp1, tp2 = take_profits(entry_high, stop, cfg)
    qty = position_size(entry_high, stop, cfg, capital_available)
    if qty <= 0:
        return None
    return Signal(
        code=item.code, name=item.name, setup=setup, price=price,
        entry_low=entry_low, entry_high=entry_high, stop=stop, tp1=tp1, tp2=tp2, qty=qty,
        reason=f"{why} · 당일 {today_chg:+.1%} · 지수 {index_change:+.1%}",
    )


# ---------------------------------------------------------------- 익절가 계산
def take_profits(entry: float, stop: float, cfg: Config) -> tuple:
    r = cfg.risk
    R = entry - stop
    tp1 = ceil_tick(entry * (1 + r.tp1_pct)) if r.tp1_pct > 0 else ceil_tick(entry + r.tp1_r * R)
    tp2 = max(ceil_tick(entry + r.tp2_r * R), tp1)
    return tp1, tp2


def stop_after_tp1(pos: Position, cfg: Config) -> float:
    if cfg.risk.after_tp1_stop == "keep":
        return pos.stop
    return ceil_tick(pos.entry * 1.003)              # 본전(+비용)


def tp1_qty(qty: int, cfg: Config) -> int:
    if qty <= 1:
        return qty
    return min(qty - 1, max(1, int(qty * cfg.risk.tp1_fraction)))


# ---------------------------------------------------------------- 보유 종목 감시
def manage_position(pos: Position, price: float, cfg: Config = None) -> Decision:
    """현재가로 손절/익절 판단. 30분 스캔과 별개로 1분마다 호출된다."""
    cfg = cfg or Config()
    if price <= pos.stop:
        return Decision(pos.code, "SELL_ALL", price, f"손절가 {pos.stop:,.0f} 도달")
    if price >= pos.tp2:
        return Decision(pos.code, "SELL_ALL", price, f"2차 익절가 {pos.tp2:,.0f} 도달")
    if price >= pos.tp1 and not pos.tp1_done:
        ns = stop_after_tp1(pos, cfg)
        what = "본전으로 상향" if ns != pos.stop else "유지 (익절분으로 손실 상쇄)"
        return Decision(pos.code, "SELL_HALF", price,
                        f"1차 익절가 {pos.tp1:,.0f} 도달 → {cfg.risk.tp1_fraction:.0%} 매도, 손절가 {ns:,.0f} {what}",
                        new_stop=ns)
    return Decision(pos.code, "HOLD", price, "보유 유지")


# ---------------------------------------------------------------- 15:00 스윙 전환
def swing_decision(
    pos: Position,
    today: Sequence[Candle],
    daily: Sequence[Candle],
    index_change: float,
    cfg: Config,
) -> Decision:
    """데이트레이딩 포지션을 정리할지, 스윙으로 넘길지.

    원칙: 기본은 당일 정리. '장(지수)은 약한데 종목은 강할 때'만 스윙 전환.
    daily = 어제까지의 일봉, today = 오늘 분봉.
    """
    s = cfg.swing
    price = today[-1].close
    pnl = price / pos.entry - 1
    hi, lo = max(c.high for c in today), min(c.low for c in today)
    closes = [c.close for c in daily] + [price]
    checks = {
        "장 약세": index_change <= s.market_weak_pct,
        "손익 양호": pnl >= s.min_pnl_pct,
        "고가권 유지": close_location(hi, lo, price) >= s.min_close_location,
        "5·20일선 위": len(closes) >= 20 and price > sma(closes, 5) and price > sma(closes, 20),
        "VWAP 위": price > vwap(today),
    }
    failed = [k for k, ok in checks.items() if not ok]
    if failed:
        return Decision(pos.code, "SELL_ALL", price,
                        f"당일 정리 (스윙 조건 미달: {', '.join(failed)}) · 손익 {pnl:+.1%}")
    new_stop = floor_tick(max(lo, pos.entry * (1 - s.stop_pct)))
    return Decision(pos.code, "SWING", price,
                    f"장은 약하지만({index_change:+.1%}) 종목이 강함 → 스윙 전환, "
                    f"손절가 {new_stop:,.0f}, 최대 {s.max_hold_days}거래일",
                    new_stop=new_stop)


def swing_expired(pos: Position, cfg: Config) -> bool:
    return pos.mode == "SWING" and pos.swing_days >= cfg.swing.max_hold_days
