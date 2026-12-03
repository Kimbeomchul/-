"""모의 체결 · 장부 · Claude 판단 · 토스 응답 파싱 · 봇 진입/청산 흐름."""
import json
import os
import stat
from datetime import datetime
from pathlib import Path

from kstock_bot.bot import Bot
from kstock_bot.broker import FEE, TAX, PaperBroker
from kstock_bot.config import Config
from kstock_bot.indicators import aggregate
from kstock_bot.judge import ClaudeJudge
from kstock_bot.ledger import Ledger
from kstock_bot.models import Candle, Position, Signal
from kstock_bot.strategy import stop_after_tp1, take_profits, tp1_qty
from kstock_bot.toss import _candles

CFG = Config()


class FakeMarket:
    name = "fake"

    def __init__(self, prices):
        self.prices = dict(prices)

    def last_price(self, code):
        return self.prices[code]

    def last_prices(self, codes):
        return {c: self.prices[c] for c in codes}


# ------------------------------------------------------------ 익절 설정
def test_default_partial_take_profit_is_one_point_five_percent():
    tp1, tp2 = take_profits(10_000, 9_750, CFG)
    assert tp1 == 10_150 and tp2 == 10_630
    p = Position("x", "X", 10_000, 10, 9_750, tp1, tp2, "")
    assert stop_after_tp1(p, CFG) >= 10_000            # 기본: 1차 익절 후 본전 손절
    keep = Config(); keep.risk.after_tp1_stop = "keep"
    assert stop_after_tp1(p, keep) == 9_750
    assert tp1_qty(10, CFG) == 5 and tp1_qty(1, CFG) == 1 and tp1_qty(3, CFG) == 1


def test_default_one_position():
    assert CFG.risk.max_positions == 1


# ------------------------------------------------------------ 모의 체결
def test_paper_broker_costs_and_persistence(tmp_path: Path):
    m = FakeMarket({"A": 10_000})
    b = PaperBroker(m, tmp_path, 3_000_000)
    f = b.buy("A", 100, 10_100)
    assert f.qty == 100 and f.price == 10_010                    # 0.1% 슬리피지 → 호가단위 올림
    assert f.net == 10_010 * 100 + round(10_010 * 100 * FEE)
    assert b.cash() == 3_000_000 - f.net
    m.prices["A"] = 10_300
    s = b.sell("A", 100)
    assert s.price == 10_280 and s.cost == round(10_280 * 100 * (FEE + TAX))
    b2 = PaperBroker(m, tmp_path, 3_000_000)                    # 껐다 켜도 현금 유지
    assert b2.cash() == b.cash() and b2.holdings() == {}


def test_paper_broker_refuses_chasing(tmp_path: Path):
    b = PaperBroker(FakeMarket({"A": 10_200}), tmp_path, 3_000_000)
    assert b.buy("A", 10, 10_100) is None


# ------------------------------------------------------------ 장부
def test_ledger_text_files(tmp_path: Path):
    m = FakeMarket({"A": 10_000})
    b = PaperBroker(m, tmp_path, 3_000_000)
    led = Ledger(tmp_path, 3_000_000, "모의투자")
    f = b.buy("A", 100, 10_100)
    led.record(f, "에이", "전일고가 돌파")
    m.prices["A"] = 9_800
    s = b.sell("A", 100)
    led.record(s, "에이", "손절", pnl=s.net - f.net)
    text = led.write_balance(b.cash(), {}, {})
    assert "시작 자금" in text and "승률 0%" in text
    lines = (tmp_path / "거래내역.txt").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and "매수" in lines[0] and "손익 -" in lines[1]
    assert led.stats()["sells"] == 1


# ------------------------------------------------------------ 봇 진입 → 1차익절 → 본전 청산
def _signal(price=10_000):
    return Signal("A", "에이", "전일고가 돌파", price, 9_950, 10_050, 9_750, 10_200, 10_800, 50, "테스트")


def test_bot_enter_partial_exit_and_breakeven(tmp_path: Path):
    m = FakeMarket({"A": 10_000})
    bot = Bot(m, PaperBroker(m, tmp_path, 3_000_000), CFG, tmp_path)
    assert bot._enter(_signal(), "")
    p = bot.state.positions["A"]
    assert p.qty == 50 and p.tp1 == take_profits(p.entry, p.stop, CFG)[0]
    m.prices["A"] = p.tp1 + 10
    bot.monitor()
    p = bot.state.positions["A"]
    assert p.tp1_done and p.qty == 25 and p.stop >= p.entry
    m.prices["A"] = p.stop - 10
    bot.monitor()
    assert "A" not in bot.state.positions
    st = bot.ledger.stats()
    assert st["sells"] == 2 and (tmp_path / "잔고.txt").exists()


def test_reconcile_drops_positions_missing_from_account(tmp_path: Path):
    m = FakeMarket({"A": 10_000})
    bot = Bot(m, PaperBroker(m, tmp_path, 3_000_000), CFG, tmp_path)
    bot.state.positions["Z"] = Position("Z", "제트", 1000, 5, 900, 1100, 1200, "")
    bot.reconcile()
    assert "Z" not in bot.state.positions


# ------------------------------------------------------------ Claude 판단 (가짜 claude 실행파일)
def _fake_claude(tmp_path: Path, body: str) -> str:
    exe = tmp_path / "claude"
    exe.write_text("#!/bin/sh\ncat > /dev/null\ncat <<'JSON'\n" + body + "\nJSON\n")
    exe.chmod(exe.stat().st_mode | stat.S_IEXEC)
    return str(exe)


def test_judge_parses_decisions(tmp_path: Path):
    inner = json.dumps({"decisions": [{"code": "A", "approve": False, "reason": "유상증자 공시"}]}, ensure_ascii=False)
    j = ClaudeJudge(tmp_path)
    j.exe = _fake_claude(tmp_path, json.dumps({"type": "result", "result": "```json\n" + inner + "\n```"}))
    out = j.review([_signal()], "KOSPI +0.1%", {})
    assert out["A"] == (False, "유상증자 공시")
    assert "거절" in (tmp_path / "claude_판단.txt").read_text(encoding="utf-8")


def test_judge_falls_back_to_rules_on_garbage(tmp_path: Path):
    j = ClaudeJudge(tmp_path)
    j.exe = _fake_claude(tmp_path, "usage limit reached")
    assert j.review([_signal()], "", {})["A"][0] is True


def test_judge_disabled_without_claude(tmp_path: Path):
    j = ClaudeJudge(tmp_path, enabled=False)
    assert not j.available and j.review([_signal()], "", {})["A"][0] is True


# ------------------------------------------------------------ 토스 응답 파싱
def test_toss_minute_candles_are_converted_to_start_time_and_oldest_first():
    rows = [{"timestamp": "2026-12-03T09:02:00+09:00", "openPrice": "101", "highPrice": "102", "lowPrice": "100",
             "closePrice": "102", "volume": "7"},
            {"timestamp": "2026-12-03T09:01:00+09:00", "openPrice": "100", "highPrice": "101", "lowPrice": "99",
             "closePrice": "101", "volume": "5"}]
    c = _candles(rows, minute_end=True)
    assert [x.ts.minute for x in c] == [0, 1] and c[0].close == 101


def test_aggregate_five_minutes():
    t = datetime(2026, 12, 3, 9, 0)
    mins = [Candle(t.replace(minute=i), 100 + i, 101 + i, 99 + i, 100 + i, 10) for i in range(10)]
    five = aggregate(mins, 5)
    assert len(five) == 2 and five[0].open == 100 and five[0].close == 104 and five[0].high == 105
    assert five[1].volume == 50


def test_full_day_ticks_without_errors(tmp_path: Path):
    """08:00~15:55 를 1분 간격으로 돌려 모든 작업이 한 번씩, 오류 없이 실행되는지."""
    from datetime import timedelta
    from kstock_bot.data import DemoMarket
    t0 = datetime(2026, 12, 3, 8, 0)
    m = DemoMarket(now=t0.replace(hour=10))
    bot = Bot(m, PaperBroker(m, tmp_path / "test", 3_000_000), CFG, tmp_path / "test")
    errors = []
    bot.notify.send = lambda text: errors.append(text) if "오류" in text else None
    t = t0
    while t <= t0.replace(hour=15, minute=55):
        bot.tick(t)
        t += timedelta(minutes=1)
    jobs = {k.split("-")[-1] for k in bot.done}
    assert {"premarket", "scan", "swing_check", "force_exit", "summary", "collect"} <= jobs
    assert not errors
    assert (tmp_path / "test" / "잔고.txt").exists()
