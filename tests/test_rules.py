"""위험 검사 · 합의 · 장 시간 · 가격 단위 (순수 함수)."""
from datetime import date, datetime

import pytest

from kstock_bot.agent import extract_json, parse_reset
from kstock_bot.brackets import breakeven, legs, split_tp1
from kstock_bot.config import Config
from kstock_bot.consensus import merge, risk_reducing_only
from kstock_bot.models import Position
from kstock_bot.px import ceil_px, floor_px, fmt, market_of, money, px_str
from kstock_bot.risk import BotState, Quote, SleeveState, auto_tier, plan_adjust, plan_buy
from kstock_bot.sessions import SessionClock, fallback_sessions, local_today, parse_calendar

CFG = Config()


def kr_plan(req, q=None, sleeve=None, budget=2_000_000, cash=2_000_000, prices=None):
    q = q or Quote(price=10_000, prev_close=9_900, spread_pct=0.001)
    return plan_buy(dict({"symbol": "005930"}, **req), q, sleeve or SleeveState("KR", start_budget=budget), CFG.kr,
                    CFG.us_filter, budget, cash, prices or {}, 0.00015)


def us_plan(req, q, sleeve=None, budget=700.0, cash=700.0):
    return plan_buy(dict({"symbol": "abcd"}, **req), q, sleeve or SleeveState("US", start_budget=budget), CFG.us,
                    CFG.us_filter, budget, cash, {}, 0.001)


# ------------------------------------------------------------ 가격 단위
def test_price_units():
    assert market_of("005930") == "KR" and market_of("0101N0") == "KR" and market_of("AAPL") == "US"
    assert floor_px("KR", 23_123) == 23_100 and ceil_px("KR", 23_123) == 23_150
    assert floor_px("US", 12.3456) == 12.34 and ceil_px("US", 12.3411) == 12.35 and ceil_px("US", 0.12341) == 0.1235
    assert px_str("KR", 70100.0) == "70100" and px_str("US", 12.5) == "12.50" and px_str("US", 0.5) == "0.5000"
    assert fmt("US", 3.5) == "$3.50" and money("USD", -2.5, True) == "-$2.50" and money("KRW", 1500, True) == "+1,500원"


# ------------------------------------------------------------ 매수 검사
def test_plan_buy_sizes_by_one_percent_risk_and_weight_cap():
    p = kr_plan({"limit": 10_000, "stop": 9_800, "tp1": 10_200, "tp2": 10_400})
    assert p.ok, p.reason
    # 위험 1% = 20,000원 / 주당 200원 = 100주, 비중 40% = 80주 → 80주
    assert p.qty == 80 and p.tp1_qty == 27 and p.stop == 9_800  # 1차 익절 때 1/3 만
    assert p.tp1 >= 10_200                                     # 1차 익절 최소 1R (손절폭 200원)
    assert p.tp2 >= 10_000 + 3 * 200                           # 2차 익절 3R


def test_plan_buy_clamps_stop_and_rejects_chasing():
    wide = kr_plan({"limit": 10_000, "stop": 9_000})
    assert wide.ok and wide.stop == 9_650 and any("좁힘" in n for n in wide.notes)
    tight = kr_plan({"limit": 10_000, "stop": 9_990})
    assert tight.ok and tight.stop == 9_880
    assert kr_plan({"limit": 10_090, "stop": 9_800}).ok                 # +0.9% 는 허용 (추격 한도 1%)
    chase = kr_plan({"limit": 10_110, "stop": 9_800})
    assert not chase.ok and "추격" in chase.reason
    assert not kr_plan({"limit": 10_000, "stop": 10_000}).ok


def test_plan_buy_daily_rules():
    s = SleeveState("KR", start_budget=2_000_000, realized_today=-40_000)
    assert "손실 한도" in kr_plan({"stop": 9_800}, sleeve=s).reason
    s = SleeveState("KR", start_budget=2_000_000, stopped_today=["005930"])
    assert "손절한 종목" in kr_plan({"stop": 9_800}, sleeve=s).reason
    s = SleeveState("KR", start_budget=2_000_000, realized_today=25_000, target_hit=True)
    p = kr_plan({"stop": 9_800}, sleeve=s)
    assert p.ok and any("절반" in n for n in p.notes) and p.qty <= 80
    s = SleeveState("KR", start_budget=2_000_000, realized_today=5_000, target_hit=True,
                    halted="목표 달성 후 전체 이익이 +0.25% 로 줄어 번 돈 지키기")
    assert "번 돈" in kr_plan({"stop": 9_800}, sleeve=s).reason


def test_kr_warning_rejected_and_hot_stock_small():
    assert "투자경고" in kr_plan({"stop": 9_800}, q=Quote(10_000, 9_900, warnings=["OVERHEATED"])).reason
    hot = kr_plan({"stop": 9_800, "risk": "normal"}, q=Quote(10_000, 8_400))
    assert hot.ok and hot.tier == "very_high" and hot.qty <= int(2_000_000 * 0.15 // 10_000)


def test_us_filters_and_tiers():
    uf = CFG.us_filter
    assert "동전주" in us_plan({"stop": 1.4}, Quote(1.5, 1.4)).reason
    assert "유동성" in us_plan({"stop": 9.5}, Quote(10, 9.8, dollar_volume=1e6)).reason
    assert "호가" in us_plan({"stop": 9.5}, Quote(10, 9.8, spread_pct=0.02, dollar_volume=9e6)).reason
    small = us_plan({"stop": 9.6, "risk": "normal"}, Quote(10, 9.0, spread_pct=0.001, market_cap=1e8, dollar_volume=9e7))
    assert small.ok and small.tier == "very_high"
    # 아주 위험 = 1회 손실 1/4, 비중 15%
    assert small.risk_amount <= 700 * 0.01 + 1e-9 and small.notional >= 150   # 아주 위험이라도 최소 $150 (손실은 보통 1회 한도 안)
    s = SleeveState("US", start_budget=700, positions={"XYZ": Position("XYZ", "x", 5, 3, 4.8, 5.2, 5.4, "", market="US",
                                                                          risk="very_high")})
    again = us_plan({"stop": 9.6}, Quote(10, 9.0, spread_pct=0.001, market_cap=1e8, dollar_volume=9e7), sleeve=s)
    assert not again.ok and "1개까지" in again.reason
    tier, why, _ = auto_tier("US", Quote(10, 6.0, market_cap=5e9), uf)
    assert tier == "very_high" and any("급등" in w for w in why)


def test_keep_positions_do_not_block_new_entries():
    keep = {f"00000{i}": Position(f"00000{i}", "x", 1000, 1, 960, 1050, 1100, "", mode="KEEP") for i in range(3)}
    s = SleeveState("KR", start_budget=2_000_000, positions=keep)
    assert s.active_count() == 0
    assert kr_plan({"stop": 9_800}, sleeve=s).ok


def test_plan_adjust_only_raises_stop():
    p = Position("005930", "삼성", 10_000, 10, 9_800, 10_200, 10_400, "", tp1_done=True)
    ch, notes = plan_adjust(p, {"stop": 9_700}, 10_100)
    assert ch == {} and "올리기만" in notes[0]
    ch, _ = plan_adjust(p, {"stop": 9_950, "tp2": 10_600}, 10_100)
    assert ch == {"stop": 9_950, "tp2": 10_600}


def test_plan_adjust_before_tp1_keeps_stop_until_one_r():
    p = Position("SNDK", "샌디스크", 101.59, 6, 99.40, 104.0, 106.0, "", market="US")
    ch, notes = plan_adjust(p, {"stop": 101.15}, 101.9)         # 어제 샌디스크: 1R 오르기 전 바짝 올림 → 막음
    assert ch == {} and "손절가 유지" in notes[0]
    ch, notes = plan_adjust(p, {"stop": 103.5}, 104.2)          # 1R(+2.19) 넘게 오름 → 본전까지만
    assert ch == {"stop": 101.90} and "본전까지만" in notes[0]
    p.stop = 101.90
    ch, notes = plan_adjust(p, {"stop": 103.0}, 104.5)
    assert ch == {} and "이미 본전" in notes[0]


def test_brackets():
    p = Position("005930", "삼성", 10_000, 10, 9_800, 10_200, 10_400, "", tp1_qty=split_tp1(10, 0.5))
    assert legs(p) == [{"qty": 5, "tp": "tp1", "price": 10_200}, {"qty": 5, "tp": "tp2", "price": 10_400}]
    p.tp1_done, p.qty = True, 5
    assert legs(p) == [{"qty": 5, "tp": "tp2", "price": 10_400}]
    assert breakeven(p, 0.003) == 10_030                 # 평단 +0.3% (호가 10원 단위)
    assert split_tp1(1, 0.5) == 1 and split_tp1(3, 0.5) == 1


def test_state_roundtrip(tmp_path):
    st = BotState()
    st.sleeves["US"].positions["AAPL"] = Position("AAPL", "Apple", 200, 2, 196, 205, 210, "", market="US", risk="high",
                                                  orders=[{"id": "c1", "qty": 1, "tp": "tp1"}])
    st.save(tmp_path / "s.json")
    st2 = BotState.load(tmp_path / "s.json")
    p = st2.sleeves["US"].positions["AAPL"]
    assert p.market == "US" and p.orders[0]["id"] == "c1" and p.currency == "USD"


# ------------------------------------------------------------ 두 모델 합의
def test_consensus_buy_needs_both_and_is_conservative():
    a = [{"action": "BUY", "symbol": "aapl", "limit": 100, "stop": 97, "tp1": 103, "tp2": 106, "risk": "normal", "reason": "a"}]
    b = [{"action": "BUY", "symbol": "AAPL", "limit": 99.5, "stop": 97.5, "tp1": 102.5, "tp2": 107, "risk": "high", "reason": "b"}]
    out, notes = merge(a, b)
    assert out == [{"action": "BUY", "symbol": "AAPL", "risk": "high", "reason": "Claude: a / Codex: b",
                    "limit": 99.5, "stop": 97.5, "tp1": 102.5, "tp2": 106}]
    out, notes = merge(a, [])
    assert out == [] and "Claude만" in notes[0]
    out, notes = merge(a, [{"action": "BUY", "symbol": "MSFT", "stop": 1}])
    assert out == [] and len(notes) == 2


def test_consensus_sell_and_stop_raise():
    out, _ = merge([{"action": "SELL", "symbol": "005930"}], [{"action": "SELL", "symbol": "005930"}])
    assert out[0]["action"] == "SELL"
    out, notes = merge([{"action": "SELL", "symbol": "005930"}], [{"action": "ADJUST", "symbol": "005930", "stop": 70_000}])
    assert out == [{"action": "ADJUST", "symbol": "005930", "stop": 70_000, "reason": out[0]["reason"]}]
    out, _ = merge([{"action": "ADJUST", "symbol": "X1", "stop": 10, "tp2": 13}],
                   [{"action": "ADJUST", "symbol": "X1", "stop": 9.5, "tp2": 12.5}])
    assert out[0]["stop"] == 9.5 and out[0]["tp2"] == 12.5
    out, notes = merge([{"action": "SELL", "symbol": "005930"}], [])
    assert out == [] and "보류" in notes[0]
    assert risk_reducing_only([{"action": "BUY", "symbol": "A"}, {"action": "ADJUST", "symbol": "B", "stop": 5}]) == \
        [{"action": "ADJUST", "symbol": "B", "stop": 5, "reason": "(Claude 단독, 손절가 상향만) "}]


# ------------------------------------------------------------ 답 파싱 · 한도
def test_extract_json_and_reset_parsing():
    assert extract_json('설명\n```json\n{"actions": []}\n```') == {"actions": []}
    assert extract_json("no json") is None
    now = datetime(2026, 12, 3, 10, 0)
    assert parse_reset("Claude usage limit reached|1796263200", now).year == 2026
    assert parse_reset("limit reached · resets 3pm", now) == datetime(2026, 12, 3, 15, 0)
    assert parse_reset("You've hit your usage limit. Try again in 2 hours 5 minutes.", now) == datetime(2026, 12, 3, 12, 6)
    assert parse_reset("something", now) == datetime(2026, 12, 3, 10, 30)


# ------------------------------------------------------------ 장 시간
def test_parse_toss_calendars():
    kr = {"today": {"date": "2026-12-03", "integrated": {"regularMarket": {
        "startTime": "2026-12-03T09:00:00+09:00", "endTime": "2026-12-03T15:30:00+09:00"}}}}
    s = parse_calendar("KR", kr)[0]
    assert (s.open.hour, s.close.hour, s.close.minute) == (9, 15, 30)
    us = {"today": {"date": "2026-12-03", "regularMarket": {
        "startTime": "2026-12-03T09:30:00-05:00", "endTime": "2026-12-03T16:00:00-05:00"}}}
    s = parse_calendar("US", us)[0]
    assert s.open == datetime(2026, 12, 3, 23, 30) and s.close == datetime(2026, 12, 4, 6, 0)


def test_fallback_sessions_skip_weekend_and_holiday_and_dst():
    sat = datetime(2026, 12, 5, 10, 0)
    assert all(datetime.fromisoformat(s.day).weekday() < 5 for s in fallback_sessions("KR", sat))
    assert "2026-12-25" not in [s.day for s in fallback_sessions("KR", datetime(2026, 12, 24, 10))]
    summer = [s for s in fallback_sessions("US", datetime(2026, 7, 1, 12)) if s.day == "2026-07-01"][0]
    assert summer.open.hour == 22 and summer.close.hour == 5


def test_session_clock_uses_api_and_skips_closed_day():
    class Cal:
        def calendar(self, market):
            return {"today": {"date": "2026-12-03"}}           # 휴장일: 정규장 정보 없음
    clock = SessionClock(Cal(), ("KR",))
    assert clock.session("KR", datetime(2026, 12, 3, 10, 0)) is None
    assert local_today("US", datetime(2026, 12, 4, 1, 0)) == "2026-12-03"
