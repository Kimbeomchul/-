"""봇 전체 흐름: 데모 하루 · 껐다 켜기(이어서 진행) · 실계좌 대조 · 도구."""
from datetime import datetime, time, timedelta

import pytest

from kstock_bot.brackets import Exit, legs
from kstock_bot.config import Config
from kstock_bot.demo import VirtualClock, make_demo_bot, run_demo, run_until
from kstock_bot.ledger import Ledger
from kstock_bot.models import Fill, Position
from kstock_bot.px import market_of
from kstock_bot.tools import Tools

DAY = datetime(2026, 12, 3).date()


def at(h, m=0, day=DAY):
    return datetime.combine(day, time(h, m))


# ------------------------------------------------------------ 데모 하루 (국장 낮 + 미장 밤)
def test_demo_full_day(tmp_path):
    home = run_demo(tmp_path / "test")
    st = Ledger(home, "x").stats()
    assert st["KR"]["sells"] >= 3 and st["KR"]["realized"] > 0
    assert st["US"]["sells"] >= 2
    txt = (home / "거래내역.txt").read_text(encoding="utf-8")
    assert "[국장] 매수" in txt and "[미장] 매수" in txt and "1차 익절" in txt and "손절가" in txt
    log = (home / "실시간로그.txt").read_text(encoding="utf-8-sig")
    assert log.startswith("===== 주식 봇 실시간 로그 2026-") or "실시간 로그" in log.splitlines()[0]
    assert "🧠 [국장 장전 브리핑]" in log and "🧠 [국장 판단]" in log and "🧠 [미장 판단]" in log
    assert "사유: 외국인 순매수 1위" in log and "검토했지만 안 산 종목" in log and "📌 [국장 실행 결과]" in log
    assert "🔎 [국장] 데모 판단자에게 판단 요청" in log
    assert "본전" in log and "아주 위험" in log
    assert "미장 마감 전 정리" in log or "따라 올리는 손절" in log          # 1차 익절 뒤엔 손절가가 따라 올라감
    assert "[국장 오늘 마감]" in log and "[미장 오늘 마감]" in log           # 장 끝나면 결과 알림
    assert list((home.parent / "minute").glob("*/900001.csv"))               # 국장 분봉 저장
    assert (home / "잔고.txt").exists() and (home / "state.json").exists()


def test_tick_schedule_brief_entry_window_and_force_exit(tmp_path):
    clock = VirtualClock(at(8, 30))
    with clock:
        bot = make_demo_bot(tmp_path / "h", clock, DAY)
        run_until(bot, clock, at(9, 14))
        assert bot.state.brief["KR"]["day"] == "2026-12-03"          # 08:40 장전 브리핑
        assert bot.agent.calls == []                                 # 09:15 전에는 판단 안 함
        run_until(bot, clock, at(9, 16))
        assert bot.agent.calls and "900001" in bot.sleeve("KR").positions
        assert bot.entry_window("KR", at(14, 31))[0] is False
        run_until(bot, clock, at(15, 20))
        assert all(p.mode != "DAY" for p in bot.sleeve("KR").positions.values())   # 15:15 정리


# ------------------------------------------------------------ 껐다 켜도 이어서 (모의)
def test_restart_resumes_and_replays_fills_while_off(tmp_path):
    home = tmp_path / "test"
    clock = VirtualClock(at(8, 30))
    with clock:
        bot = make_demo_bot(home, clock, DAY)
        run_until(bot, clock, at(9, 20))
        p = bot.sleeve("KR").positions["900001"]
        assert p.qty > 0 and p.orders and not p.tp1_done
        cash_before = bot.broker.cash("KR")
        del bot                                                      # 봇 꺼짐
        clock.t = at(11, 0)                                          # 1시간 40분 뒤 다시 켬
        bot2 = make_demo_bot(home, clock, DAY)
        assert "900001" in bot2.sleeve("KR").positions               # 이전 상태 기억
        report = bot2.reconcile()
    assert "꺼져 있던 동안" in report and "1차 익절" in report
    assert "900001" not in bot2.sleeve("KR").positions               # 꺼져 있던 동안 익절·본전 처리 끝
    assert bot2.broker.cash("KR") > cash_before
    assert bot2.sleeve("KR").entries_today == 1 and bot2.sleeve("KR").day == "2026-12-03"
    assert "오늘(2026-12-03) 손익 +" in report


# ------------------------------------------------------------ 실계좌 대조
class FakeRealBroker:
    real = True

    def __init__(self, held, opens):
        self.held, self.opens = held, opens
        self.protected, self.cancelled, self.exits = [], [], {}
        self.n = 0

    def cash(self, mk="KR"):
        return 1_000_000.0 if mk == "KR" else 500.0

    def positions(self, mk=None):
        return {k: v for k, v in self.held.items() if mk is None or market_of(k) == mk}

    def holdings(self, mk=None):
        return {k: v["qty"] for k, v in self.positions(mk).items()}

    def open_conditionals(self, symbol=None):
        return list(self.opens)

    def fee_rates(self):
        return {"KR": 0.00015, "US": 0.001}

    def protect(self, pos, slip, expire_days=1):
        self.n += 1
        pos.orders = [{"id": f"new{self.n}_{i}", "qty": l["qty"], "tp": l["tp"]} for i, l in enumerate(legs(pos))]
        pos.guard = "server"
        self.protected.append((pos.code, expire_days))
        return True

    def unprotect(self, pos):
        self.cancelled += [g["id"] for g in pos.orders]
        pos.orders = []

    def cancel_conditional(self, cid):
        self.cancelled.append(cid)

    def poll_exits(self, pos, price, scfg=None, **kw):
        return self.exits.pop(pos.code, []), False

    def sell(self, code, qty, wait_sec=30):
        return Fill("SELL", code, qty, 100.0, 0.0, qty * 100.0, "", market_of(code))


def real_bot(tmp_path, held, opens, positions):
    from kstock_bot.bot import Bot
    from kstock_bot.data import DemoMarket
    clock = VirtualClock(at(10, 0))
    clock.__enter__()
    cfg = Config()
    cfg.markets = ("KR",)
    m = DemoMarket(day=DAY, clock=clock.now)
    b = FakeRealBroker(held, opens)
    bot = Bot(m, b, cfg, tmp_path / "real", None, title="실거래")
    bot.sleeve("KR").positions.update(positions)
    return bot, b, clock


def P(code, qty, orders=(), **kw):
    return Position(code, f"종목{code}", 10_000, qty, 9_800, 10_200, 10_400, "2026-12-03T09:30", tp1_qty=qty // 2,
                    orders=[dict(o) for o in orders], **kw)


def test_real_restart_checks_holdings_and_server_orders(tmp_path):
    held = {"900001": {"qty": 10, "avg": 10_000, "name": "a", "price": 10_100},
            "900002": {"qty": 4, "avg": 10_000, "name": "b", "price": 10_100},
            "900003": {"qty": 5, "avg": 10_000, "name": "c", "price": 10_100},
            "900004": {"qty": 7, "avg": 50_000, "name": "내가 산 종목", "price": 51_000},
            "900006": {"qty": 3, "avg": 90_000, "name": "직접 OCO 건 종목", "price": 92_000}}
    opens = [{"id": "co1", "symbol": "900001", "qty": 5, "triggers": [9_800, 10_200], "sell": True},
             {"id": "co2", "symbol": "900001", "qty": 5, "triggers": [9_800, 10_400], "sell": True},
             {"id": "co9", "symbol": "900002", "qty": 2, "triggers": [9_800, 10_200], "sell": True},   # 기록에 없는 봇 주문
             {"id": "u1", "symbol": "900006", "qty": 3, "triggers": [85_000, 99_000], "sell": True}]
    positions = {
        "900001": P("900001", 10, [{"id": "co1", "qty": 5, "tp": "tp1"}, {"id": "co2", "qty": 5, "tp": "tp2"}]),
        "900002": P("900002", 4, [{"id": "co3", "qty": 2, "tp": "tp1"}, {"id": "co4", "qty": 2, "tp": "tp2"}]),
        "900003": P("900003", 10, [{"id": "co5", "qty": 5, "tp": "tp1"}, {"id": "co6", "qty": 5, "tp": "tp2"}]),
        "900005": P("900005", 3, [{"id": "co7", "qty": 3, "tp": "tp1"}]),
    }
    bot, b, clock = real_bot(tmp_path, held, opens, positions)
    b.exits["900003"] = [Exit("TP1", Fill("SELL", "900003", 5, 10_200, 10, 50_990, "t1", "KR"))]
    try:
        report = bot.reconcile()
    finally:
        clock.__exit__()
    kr = bot.sleeve("KR").positions
    assert [c for c, _ in b.protected] == ["900002", "900003"]          # 살아 있는 900001 은 그대로
    assert kr["900001"].orders[0]["id"] == "co1"
    assert "co9" in b.cancelled                                          # 기록 직전에 꺼져 남은 봇 주문 정리
    assert "900005" not in kr and "계좌에 없음" in report
    assert kr["900003"].tp1_done and kr["900003"].qty == 5 and kr["900003"].stop == 10_030   # 본전으로
    assert "꺼져 있던 동안 1차 익절 5주" in report
    assert "확인 ✅" in report and "다시 등록 🔁" in report
    assert "내가 산 종목(900004) 7주 — 봇 관리 아님 · 자동 손절·익절 없음" in report
    assert "직접 건 조건주문 있음 → 그대로 둠" in report
    assert "900004" not in kr                                           # 기본은 건드리지 않음


def test_adopt_takes_over_unprotected_holdings_only(tmp_path):
    held = {"900004": {"qty": 7, "avg": 50_000, "name": "내가 산 종목", "price": 51_000},
            "900006": {"qty": 3, "avg": 90_000, "name": "직접 OCO", "price": 92_000}}
    opens = [{"id": "u1", "symbol": "900006", "qty": 3, "triggers": [85_000, 99_000], "sell": True}]
    bot, b, clock = real_bot(tmp_path, held, opens, {})
    try:
        report = bot.reconcile(adopt=True)
        p = bot.sleeve("KR").positions["900004"]
        price = bot.m.last_price("900004")
    finally:
        clock.__exit__()
    assert p.mode == "KEEP" and p.qty == 7 and p.entry == price and p.stop < price < p.tp1 < p.tp2
    assert ("900004", 8) in b.protected and "900006" not in bot.sleeve("KR").positions
    assert "봇이 맡음" in report
    bot.force_exit("KR")                                               # 당일 정리 대상 아님
    assert "900004" in bot.sleeve("KR").positions


def test_sync_holdings_after_manual_sell(tmp_path):
    held = {"900001": {"qty": 4, "avg": 10_000, "name": "a", "price": 10_100}}
    pos = {"900001": P("900001", 10, [{"id": "co1", "qty": 5, "tp": "tp1"}, {"id": "co2", "qty": 5, "tp": "tp2"}]),
           "900002": P("900002", 3, [{"id": "co3", "qty": 3, "tp": "tp1"}])}
    bot, b, clock = real_bot(tmp_path, held, [], pos)
    try:
        bot.sync_holdings("KR")
    finally:
        clock.__exit__()
    kr = bot.sleeve("KR").positions
    assert kr["900001"].qty == 4 and "900002" not in kr and b.protected[0][0] == "900001"


# ------------------------------------------------------------ Claude/Codex 에게 주는 도구
def test_tools_work_on_demo_data(tmp_path):
    clock = VirtualClock(at(10, 0))
    with clock:
        bot = make_demo_bot(tmp_path / "h", clock, DAY)
        t = Tools(bot)
        assert {s["name"] for s in t.specs()} >= {"get_account", "candles", "check_order", "investor_flows"}
        assert all(s["annotations"]["readOnlyHint"] for s in t.specs())
        acc = t.call("get_account", {})
        assert acc["KR"]["cash"] == 2_000_000 and acc["KR"]["can_buy"] and acc["US"]["session"]["is_open"] is False
        c5 = t.call("candles", {"symbol": "900001", "interval": "5m", "count": 6})
        assert len(c5["rows"]) == 6 and c5["vwap_today"]
        assert t.call("candles", {"symbol": "DMOA", "interval": "1d", "count": 5})["rows"]
        assert t.call("rankings", {"market": "KR", "type": "gainers"})["rows"][0]["name"]
        assert t.call("flow_rankings", {})["foreigner"]["buy"][0]["symbol"] == "900001"
        assert t.call("investor_flows", {"symbol": "DMOA"})["error"]
        ok = t.call("check_order", {"symbol": "900001", "stop": 22_700})
        assert ok["ok"] and ok["qty"] > 0
        us = t.call("check_order", {"symbol": "DMOA", "stop": 12.0})
        assert not us["ok"] and "장 시간" in us["reason"]               # 미장은 밤에만
        snap = bot.snapshot("KR")
        assert snap["candidates"] and snap["account"]["currency"] == "KRW"
        with pytest.raises(ValueError):
            t.call("place_order", {})
