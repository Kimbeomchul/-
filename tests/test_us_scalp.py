from datetime import datetime, timedelta

import pytest

from kstock_bot.broker import PaperBroker
from kstock_bot.config import Config, apply_scalp
from kstock_bot.demo import VirtualClock, make_demo_bot
from kstock_bot.journal import Journal
from kstock_bot.models import Candle, Position
from kstock_bot.risk import BotState, Quote, SleeveState, plan_buy


def config():
    cfg = apply_scalp(Config())
    cfg.markets = ("US",)
    return cfg


def quote():
    return Quote(10, prev_close=9.9, spread_pct=0.001, market_cap=5e9, dollar_volume=25e6, volume_ratio_3m=2.1, turnover_3m=1e6)


BUY = {"symbol": "DMOA", "limit": 10, "stop": 9.80}


@pytest.mark.parametrize("budget", [500, 2000, 4000])
def test_ratio_limits_and_round_trip_costs(budget):
    cfg = config()
    plan = plan_buy(BUY, quote(), SleeveState("US"), cfg.us, cfg.us_filter, budget, budget, {}, 0.001)
    assert plan.ok, plan.reason
    cost = plan.qty * plan.limit * 1.001
    assert 0 < cost <= budget * 0.30
    assert 0 < plan.risk_amount <= budget * 0.005
    assert plan.tp1_qty == plan.qty
    sale = plan.qty * plan.tp1
    proceeds = sale - round(sale * (0.001 + cfg.us.sell_levy), 2)
    assert proceeds >= cost * 1.02


def test_existing_managed_exposure_reduces_capacity():
    cfg = config()
    sleeve = SleeveState("US")
    sleeve.positions["AAPL"] = Position("AAPL", "Apple", 495, 2, 495, 500, 501, "", mode="KEEP", market="US")
    plan = plan_buy(BUY, quote(), sleeve, cfg.us, cfg.us_filter, 2000, 1010, {}, 0.001)
    assert not plan.ok


@pytest.mark.parametrize("exit_case", ["target", "close", "overnight"])
def test_full_trade_reprices_from_fill_and_reviews_after_restart(tmp_path, monkeypatch, exit_case):
    at = datetime(2026, 12, 4, 23, 50)
    clock = VirtualClock(at)
    with clock:
        cfg = config()
        bot = make_demo_bot(tmp_path, clock, at.date(), cfg)
        bot.broker = PaperBroker(bot.m, tmp_path / "usd", 0, 2000, sleep=clock.sleep)
        px = [9.94]
        monkeypatch.setattr(bot, "quote_facts", lambda symbol: quote())
        monkeypatch.setattr(bot, "regime", lambda *args: ("ok", ""))
        monkeypatch.setattr(bot.m, "last_price", lambda symbol: px[0])
        monkeypatch.setattr(bot.m, "last_prices", lambda symbols: {s: px[0] for s in symbols})
        monkeypatch.setattr(bot.m, "minutes", lambda *args: [])
        book = {"bid": 9.93, "ask": 9.94, "asks": [(9.94, 1)], "bids": [(9.93, 1000)]}
        monkeypatch.setattr(bot.m, "orderbook", lambda symbol: book)
        plan = bot.plan_buy(BUY)
        assert plan.ok, plan.reason
        assert "잔량" in bot.enter(plan, "돌파")
        assert bot.broker.cash("US") == 2000
        book["asks"] = [(9.94, 1000)]
        bot.enter(plan, "돌파")
        pos = bot.sleeve("US").positions["DMOA"]
        assert pos.entry < plan.limit and pos.tp1 < plan.tp1
        assert pos.orders == [{"id": "paper", "qty": pos.qty, "tp": "tp1"}]
        bot.state = BotState.load(bot.state_path)
        pos = bot.sleeve("US").positions["DMOA"]
        assert pos.net_target == 0.02 and pos.initial_qty == pos.qty
        paid = pos.cost_basis * pos.qty
        if exit_case != "target":
            px[0] = pos.entry * 0.999
            clock.t += timedelta(minutes=15)
        else:
            px[0] = pos.tp1
            clock.t += timedelta(seconds=4)
        bot.monitor("US")
        if exit_case != "target":
            assert "DMOA" in bot.sleeve("US").positions
            today = bot.clock.open_now("US", clock.t)
            if exit_case == "overnight":
                from kstock_bot.consensus import apply_review

                proposal = {"action": "SWING", "symbol": "DMOA", "catalyst": "공급 계약", "source": "기업 공시"}
                approved, _ = apply_review([proposal], [dict(proposal, approve=True)], "Codex", "Claude")
                assert "시간" in bot.swing("US", "DMOA", "", True, approved[0])
                clock.t = today.close - timedelta(minutes=20)
                assert "미승인" in bot.swing("US", "DMOA", "", True, proposal)
                assert "미승인" in bot.swing("US", "DMOA", "", True, dict(approved[0], source=""))
                assert "일정" in bot.swing("US", "DMOA", "", True, approved[0])
                monday_open, monday_close = today.open + timedelta(days=3), today.close + timedelta(days=3)
                calendar = bot.m.calendar("US")
                calendar["nextBusinessDay"] = {"date": "2026-12-07", "regularMarket": {
                    "startTime": monday_open.isoformat(), "endTime": monday_close.isoformat()}}
                monkeypatch.setattr(bot.m, "calendar", lambda market: calendar)
                bot.clock._cache.clear()
                assert "보유 승인" in bot.swing("US", "DMOA", "", True, approved[0])
                bot.state = BotState.load(bot.state_path)
                pos = bot.sleeve("US").positions["DMOA"]
                assert pos.carry_until_day == "2026-12-07" and pos.guard == "paper"
                bot.force_exit("US", session_day=today.day)
                assert pos.code in bot.sleeve("US").positions
                clock.t = monday_close - timedelta(minutes=10)
                bot.tick(clock.t)
            else:
                clock.t = today.close - timedelta(minutes=10)
                bot.tick(clock.t)
        assert "DMOA" not in bot.sleeve("US").positions
        review = Journal(tmp_path).recent["US"][-1]
        pnl = bot.broker.cash("US") - 2000
        assert review["net_pnl"] == pytest.approx(pnl, abs=0.005)
        assert review["net_return"] == pytest.approx(pnl / paid, abs=0.000005)
        if exit_case == "overnight":
            assert "익일 보유 기한 종료" in review["exit"] and "기업 공시" in review["carry_reason"]
        elif exit_case == "close":
            assert pnl < 0 and "마감 정리" in review["exit"]
        else:
            assert pnl >= paid * 0.02


def test_inverse_breakdown_is_symbol_specific_and_paper_only(tmp_path, monkeypatch):
    now = datetime(2026, 12, 3, 10, 0)
    clock = VirtualClock(now)
    with clock:
        bot = make_demo_bot(tmp_path, clock, now.date(), apply_scalp(Config()))
        bars = []
        for i in range(15):
            base = [110, 105, 100][i // 5]
            bars.append(Candle(now - timedelta(minutes=15-i), base, base+1, base-1, base, 100))
        monkeypatch.setattr(bot, "regime", lambda *args: ("bad", "급락"))
        monkeypatch.setattr(bot.m, "minutes", lambda *args: bars)
        monkeypatch.setattr(bot.m, "last_price", lambda s: 100)
        assert bot.entry_window("KR", now, "114800")[0]
        assert not bot.entry_window("KR", now, "005930")[0]
        monkeypatch.setattr(bot.m, "last_price", lambda s: 106)
        assert not bot.entry_window("KR", now, "114800")[0]
        bot.broker.real = True
        assert not bot.entry_window("KR", now, "114800")[0]


def test_expired_plan_or_lost_breakout_cannot_submit(tmp_path, monkeypatch):
    clock = VirtualClock(datetime(2026, 12, 3, 23, 50))
    with clock:
        cfg = config()
        bot = make_demo_bot(tmp_path, clock, clock.t.date(), cfg)
        monkeypatch.setattr(bot.m, "orderbook", lambda sym: {"bid": 9.98, "ask": 10, "asks": [(10, 100)], "bids": [(9.98, 100)]})
        plan = plan_buy(BUY, quote(), SleeveState("US"), cfg.us, cfg.us_filter, 2000, 2000, {}, 0.001)
        plan.trigger = 9.99
        assert "돌파" in bot.enter(plan, "돌파")
        plan.trigger, plan.expires = 9.97, clock.t
        assert "만료" in bot.enter(plan, "돌파")
        assert not bot.broker.holdings()


def test_missing_commission_blocks_new_live_entry(tmp_path, monkeypatch):
    clock = VirtualClock(datetime(2026, 12, 3, 23, 50))
    with clock:
        bot = make_demo_bot(tmp_path, clock, clock.t.date(), config())
        bot.broker.real = True
        monkeypatch.setattr(bot, "quote_facts", lambda s: quote())
        monkeypatch.setattr(bot, "regime", lambda *args: ("ok", ""))
        monkeypatch.setattr(bot.broker, "fee_rates", lambda: {})
        assert "수수료율" in bot.plan_buy(BUY).reason


def test_telegram_round_trip_survives_restart(tmp_path, monkeypatch):
    import sqlite3
    from kstock_bot import notify

    monkeypatch.setenv("TELEGRAM_BOT_TOKEN", "test")
    monkeypatch.setenv("TELEGRAM_CHAT_ID", "test")
    monkeypatch.setattr(notify.threading.Thread, "start", lambda self: None)
    first = notify.Notifier(tmp_path)
    first.send("거래 복기 · 비용 차감 순손익 +2.0%")
    first.send("분봉 확인", push=False)
    resumed = notify.Notifier(tmp_path)
    delivered = []
    monkeypatch.setattr(resumed, "_telegram", delivered.append)

    def stop_when_idle(timeout):
        raise StopIteration()

    monkeypatch.setattr(resumed.wake, "wait", stop_when_idle)
    with pytest.raises(StopIteration):
        resumed._deliver()
    assert delivered == ["거래 복기 · 비용 차감 순손익 +2.0%"]
    with sqlite3.connect(resumed.outbox) as db:
        assert db.execute("SELECT count(*) FROM messages").fetchone()[0] == 0


def test_two_runs_cannot_share_order_state(tmp_path):
    from kstock_bot.__main__ import _run_lock

    with _run_lock(tmp_path):
        with pytest.raises(SystemExit), _run_lock(tmp_path):
            pytest.fail("a second process could write the same trading state")
    with _run_lock(tmp_path):
        assert (tmp_path / "run.lock").is_file()


@pytest.mark.parametrize("symbol,kind", [("SOXL", "STOCK"), ("SOXS", "STOCK"), ("ABC", "FOREIGN_ETF"),
                                          ("ABC", "ETN"), ("ABC", None)])
def test_us_fund_never_enters(tmp_path, monkeypatch, symbol, kind):
    clock = VirtualClock(datetime(2026, 12, 3, 23, 50))
    with clock:
        bot = make_demo_bot(tmp_path, clock, clock.t.date(), config())
        monkeypatch.setattr(bot.m, "stock_info", lambda syms: {s: {"type": kind} for s in syms})
        monkeypatch.setattr(bot.m, "rankings", lambda *args: [{"symbol": symbol, "amount": 99e6}])
        assert not bot.candidates("US")
        assert not bot.plan_buy(dict(BUY, symbol=symbol)).ok
        raw = plan_buy(dict(BUY, symbol=symbol), quote(), SleeveState("US"), bot.cfg.us,
                       bot.cfg.us_filter, 2000, 2000, {}, 0.001)
        assert raw.ok and "개별주" in bot.enter(raw, "돌파")
        assert not bot.broker.holdings()


def test_astra_medium_and_per_symbol_stop():
    cfg = config()
    assert (cfg.codex.model, cfg.codex.effort) == ("gpt-6.2-astra", "medium")
    assert cfg.scanner("US").every_sec == 15 and cfg.scanner("KR").every_sec == 30
    def buy(stop):
        return plan_buy(dict(BUY, stop=stop), quote(), SleeveState("US"), cfg.us,
                        cfg.us_filter, 2000, 2000, {}, 0.001)
    narrow, wide = buy(9.88), buy(9.55)
    assert narrow.ok and wide.ok and (narrow.stop, wide.stop) == (9.88, 9.55)
    assert narrow.qty > wide.qty
    assert not buy(9).ok


def test_allocation_combines_reserved_stop_risk_and_total_account(tmp_path, monkeypatch):
    cfg = config()
    clock = VirtualClock(datetime(2026, 12, 3, 23, 50))
    with clock:
        bot = make_demo_bot(tmp_path, clock, clock.t.date(), cfg)
        monkeypatch.setattr(bot.broker, "cash", lambda mk: 1400000 if mk == "KR" else 2000)
        monkeypatch.setattr(bot.broker, "positions", lambda mk: {} if mk == "KR" else {"MSFT": {"qty": 2, "price": 500}})
        monkeypatch.setattr(bot, "fx", lambda: 1400.)
        assert bot._account_base() == 4000
        sl = bot.sleeve("US")
        sl.realized_today = 80
        assert bot.total_day_pct() == pytest.approx(.02)
        sl.positions["XYZ"] = Position("XYZ", "X", 10, 24, 9.80, 10.23, 10.23, "", cost_basis=10.01, market="US")
        second = plan_buy(BUY, quote(), sl, cfg.us, cfg.us_filter, 2000, 1760, {}, .001)
        assert second.ok and second.risk_amount <= 5.1
        assert second.notional < 125


def test_ai_direct_buy_requires_recent_volume_and_turnover(tmp_path, monkeypatch):
    clock = VirtualClock(datetime(2026, 12, 3, 23, 50))
    with clock:
        bot = make_demo_bot(tmp_path, clock, clock.t.date(), config())
        q = quote()
        monkeypatch.setattr(bot, "quote_facts", lambda sym: q)
        monkeypatch.setattr(bot, "regime", lambda *args: ("ok", ""))
        q.volume_ratio_3m = None
        assert "거래량" in bot.plan_buy(BUY).reason
        q.volume_ratio_3m, q.turnover_3m = 2, 100
        assert "거래대금" in bot.plan_buy(BUY).reason


def test_us_regular_entries_use_remaining_risk_after_two_holdings():
    cfg, sleeve = config(), SleeveState("US")
    for symbol in ("AAA", "BBB"):
        sleeve.positions[symbol] = Position(symbol, symbol, 10, 1, 9.8, 10.23, 10.23, "", market="US")
    def third(risk):
        return plan_buy(dict(BUY, risk=risk), quote(), sleeve, cfg.us, cfg.us_filter, 2000, 1980, {}, .001)
    assert third("normal").ok
    sleeve.positions["AAA"].risk = "very_high"
    assert not third("very_high").ok
    sleeve.positions["BBB"].qty = 100
    assert not third("normal").ok
