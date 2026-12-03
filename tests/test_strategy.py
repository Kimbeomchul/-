from datetime import date, datetime, timedelta
from pathlib import Path

import pytest

from kstock_bot.bot import Bot
from kstock_bot.broker import PaperBroker
from kstock_bot.config import Config
from kstock_bot.data import DemoMarket
from kstock_bot.indicators import ceil_tick, floor_tick, tick_size
from kstock_bot.models import Candle, Position, StockInfo, WatchItem
from kstock_bot.risk import PortfolioState, position_size
from kstock_bot.strategy import intraday_signal, manage_position, screen_daily, swing_decision

CFG = Config()
T0 = datetime(2026, 12, 3, 9, 0)


def c(o, h, l, cl, v=10_000, i=0, step=5):
    return Candle(T0 + timedelta(minutes=step * i), o, h, l, cl, v)


def uptrend_daily(n=80, start=10_000, step=0.004, vol=2_000_000):
    out, p = [], start
    for i in range(n):
        q = p * (1 + step)
        out.append(Candle(T0 - timedelta(days=n - i), p, q * 1.01, p * 0.99, q, vol))
        p = q
    return out


# ------------------------------------------------------------ 호가단위
@pytest.mark.parametrize("price,tick", [(1_999, 1), (2_000, 5), (19_990, 10), (20_000, 50),
                                         (199_900, 100), (200_000, 500), (500_000, 1_000)])
def test_tick_size(price, tick):
    assert tick_size(price) == tick


def test_tick_rounding():
    assert floor_tick(9_347) == 9_340 and ceil_tick(9_341) == 9_350
    assert floor_tick(61_234) == 61_200


# ------------------------------------------------------------ 수량
def test_position_size_caps_loss_at_one_percent():
    qty = position_size(10_000, 9_750, CFG, 3_000_000)
    assert qty * 250 <= 30_000
    assert qty * 10_000 <= 3_000_000 * CFG.risk.max_position_weight


def test_position_size_limited_by_cash():
    assert position_size(10_000, 9_750, CFG, 50_000) == 5


# ------------------------------------------------------------ 장전 선별
def test_screen_accepts_liquid_uptrend():
    w = screen_daily(StockInfo("000001", "A"), uptrend_daily(), CFG)
    assert w is not None and w.prev_close > 10_000


def test_screen_rejects_flagged_and_illiquid():
    assert screen_daily(StockInfo("000001", "A", tradable=False), uptrend_daily(), CFG) is None
    assert screen_daily(StockInfo("000001", "A"), uptrend_daily(vol=1_000), CFG) is None


def test_screen_rejects_downtrend():
    assert screen_daily(StockInfo("000001", "A"), uptrend_daily(step=-0.004), CFG) is None


# ------------------------------------------------------------ 진입 신호
ITEM = WatchItem("000001", "A", "KOSPI", 1.0, prev_close=10_000, prev_high=10_100, avg_volume20=400_000)


def vwap_pullback_candles():
    # 10,000 → 10,400 상승 후 10,200대로 눌림, 마지막 봉 양봉 반등
    px = [10_050, 10_150, 10_250, 10_350, 10_400, 10_300, 10_220, 10_180, 10_200, 10_230]
    out, prev = [], 10_020
    for i, p in enumerate(px):
        out.append(c(prev, max(prev, p) + 10, min(prev, p) - 10, p, 30_000, i))
        prev = p
    return out


def test_vwap_pullback_signal():
    s = intraday_signal(ITEM, vwap_pullback_candles(), 0.002, CFG, 3_000_000)
    assert s is not None
    assert s.entry_low <= s.entry_high and s.stop < s.entry_low < s.tp1 < s.tp2
    stop_pct = 1 - s.stop / s.entry_high
    assert CFG.risk.min_stop_pct - 0.001 <= stop_pct <= CFG.risk.max_stop_pct
    assert s.risk_won <= CFG.risk.capital * CFG.risk.risk_per_trade + 1


def test_no_signal_in_crashing_market():
    assert intraday_signal(ITEM, vwap_pullback_candles(), -0.015, CFG, 3_000_000) is None


def test_no_signal_when_volume_thin():
    thin = [Candle(x.ts, x.open, x.high, x.low, x.close, 100) for x in vwap_pullback_candles()]
    assert intraday_signal(ITEM, thin, 0.0, CFG, 3_000_000) is None


def test_no_chasing_big_gainer():
    hot = WatchItem("000001", "A", "KOSPI", 1.0, prev_close=9_000, prev_high=9_100, avg_volume20=400_000)
    assert intraday_signal(hot, vwap_pullback_candles(), 0.0, CFG, 3_000_000) is None  # 당일 +13%


# ------------------------------------------------------------ 보유 관리
POS = Position("000001", "A", entry=10_000, qty=100, stop=9_750, tp1=10_380, tp2=10_630, opened="")


def test_manage_position():
    assert manage_position(POS, 9_740).action == "SELL_ALL"
    assert manage_position(POS, 10_000).action == "HOLD"
    half = manage_position(POS, 10_400)
    assert half.action == "SELL_HALF" and half.new_stop >= 10_000
    assert manage_position(POS, 10_700).action == "SELL_ALL"


def strong_close_today():
    return [c(10_000 + 20 * i, 10_030 + 20 * i, 9_990 + 20 * i, 10_020 + 20 * i, 20_000, i) for i in range(70)]


def test_swing_when_market_weak_and_stock_strong():
    d = swing_decision(POS, strong_close_today(), uptrend_daily(60, 9_000, 0.001), -0.012, CFG)
    assert d.action == "SWING" and d.new_stop < d.price


def test_exit_when_market_fine():
    d = swing_decision(POS, strong_close_today(), uptrend_daily(60, 9_000, 0.001), 0.003, CFG)
    assert d.action == "SELL_ALL" and "장 약세" in d.reason


def test_exit_when_stock_weak():
    fading = [c(10_400 - 10 * i, 10_410 - 10 * i, 10_380 - 10 * i, 10_390 - 10 * i, 20_000, i) for i in range(70)]
    d = swing_decision(POS, fading, uptrend_daily(60, 9_000, 0.001), -0.012, CFG)
    assert d.action == "SELL_ALL"


# ------------------------------------------------------------ 하루 손실 한도
def test_daily_loss_limit_blocks_entries():
    st = PortfolioState(cash=3_000_000)
    st.realized_today = -95_000
    ok, why = st.can_enter(CFG)
    assert not ok and "손실 한도" in why


def test_swing_days_count_up_on_new_day():
    st = PortfolioState(day="2026-12-03", cash=0)
    st.positions["x"] = Position("x", "X", 1, 1, 0, 2, 3, "", mode="SWING")
    st.new_day("2026-12-04")
    assert st.positions["x"].swing_days == 1 and st.realized_today == 0


# ------------------------------------------------------------ 스케줄
def make_bot(market, tmp_path):
    return Bot(market, PaperBroker(market, tmp_path, CFG.risk.capital), CFG, tmp_path)


def test_schedule(tmp_path: Path):
    bot = make_bot(DemoMarket(now=T0), tmp_path)
    jobs = bot.jobs_for(date(2026, 12, 3))
    times = [f"{t:%H:%M}" for t, j in jobs if j == "scan"]
    assert times[0] == "09:30" and times[-1] == "14:30" and len(times) == 11
    assert ("08:00", "premarket") in [(f"{t:%H:%M}", j) for t, j in jobs]
    assert not Bot.is_trading_day(date(2026, 12, 5))     # 토요일
    assert not Bot.is_trading_day(date(2026, 12, 25))    # 성탄절


def test_tick_runs_job_once(tmp_path: Path):
    bot = make_bot(DemoMarket(now=T0.replace(hour=8)), tmp_path)
    bot.tick(T0.replace(hour=8, minute=1))
    bot.tick(T0.replace(hour=8, minute=2))
    assert sum(1 for k in bot.done if k.endswith("premarket")) == 1
    assert bot.watch
