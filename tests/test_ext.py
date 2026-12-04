"""미장 프리마켓 · 국장 애프터마켓: 한 번에 1종목, '아주 위험' 크기, 지정가 매도, 애프터 19:45 정리, 상태 줄."""
from datetime import datetime, time, timedelta

from kstock_bot.agent import AgentResult, Council
from kstock_bot.config import Config
from kstock_bot.demo import VirtualClock, make_demo_bot
from kstock_bot.sessions import parse_calendar

DAY = datetime(2026, 12, 3).date()


def at(h, m=0, day=DAY):
    return datetime.combine(day, time(h, m))


def with_ext(bot):
    """데모 장 운영 정보에 미장 프리마켓(18:00~)·국장 애프터마켓(~20:00)을 붙임 (토스 API 모양 그대로)."""
    orig = bot.m.calendar

    def cal(market):
        d = orig(market)
        t = d["today"]
        if market == "US":
            o = datetime.fromisoformat(t["regularMarket"]["startTime"][:19])
            t["preMarket"] = {"startTime": (o - timedelta(hours=5, minutes=30)).isoformat() + "+09:00",
                              "endTime": o.isoformat() + "+09:00"}
            t["dayMarket"] = {"startTime": (o - timedelta(hours=13, minutes=30)).isoformat() + "+09:00",
                              "endTime": (o - timedelta(hours=6)).isoformat() + "+09:00"}
        else:
            c = t["integrated"]["regularMarket"]["endTime"]
            t["integrated"]["afterMarket"] = {"startTime": c, "endTime": f"{DAY.isoformat()}T20:00:00+09:00"}
        return d
    bot.m.calendar = cal
    bot.clock._cache.clear()
    return bot


def buy(bot, mk, sym, now, **kw):
    p = bot.m.last_price(sym)
    a = {"action": "BUY", "symbol": sym, "limit": p, "stop": p * (0.97 if mk == "US" else 0.98),
         "tp1": p * 1.03, "tp2": p * 1.06, "risk": "normal", "reason": "재료 확인"}
    a.update(kw)
    return bot.apply_cycle(mk, AgentResult(True, data={"summary": "s", "actions": [a]}, model="t"))


def test_calendar_reads_pre_and_after_market():
    us = {"today": {"date": "2026-12-03",
                    "preMarket": {"startTime": "2026-12-03T18:00:00+09:00", "endTime": "2026-12-03T23:30:00+09:00"},
                    "regularMarket": {"startTime": "2026-12-03T23:30:00+09:00", "endTime": "2026-12-04T06:00:00+09:00"}}}
    kr = {"today": {"date": "2026-12-03", "integrated": {
        "regularMarket": {"startTime": "2026-12-03T09:00:00+09:00", "endTime": "2026-12-03T15:30:00+09:00"},
        "afterMarket": {"startTime": "2026-12-03T15:30:00+09:00", "endTime": "2026-12-03T20:00:00+09:00"}}}}
    assert parse_calendar("US", us)[0].pre_open == at(18)
    assert parse_calendar("KR", kr)[0].after_close == at(20)


def test_us_premarket_one_stock_small_size(tmp_path):
    clock = VirtualClock(at(18, 30))
    with clock:
        bot = with_ext(make_demo_bot(tmp_path / "h", clock, DAY))
        assert bot.ext_now("US")[0] == "pre"
        ok, why = bot.entry_window("US")
        assert not ok and "19:00부터" in why                       # 프리마켓 첫 60분은 진입 안 함
        clock.t = at(19, 30)
        assert bot.entry_window("US")[0]
        res = buy(bot, "US", "DMOA", clock.t)
        assert "거래대금 $0.0M < $1M" in res[0]                    # 데모엔 프리마켓 거래가 없음 → 거절
        real_qf = bot.quote_facts

        def qf(sym):
            q = real_qf(sym)
            q.dollar_volume = 3_000_000
            return q
        bot.quote_facts = qf
        res = buy(bot, "US", "DMOA", clock.t)
        p = bot.sleeve("US").positions["DMOA"]
        assert p.session == "pre" and p.risk == "very_high" and "체결" in res[0]
        res2 = buy(bot, "US", "DMOB", clock.t)
        assert "한 번에 1종목" in res2[0] and "DMOB" not in bot.sleeve("US").positions
        log = (bot.home / "실시간로그.txt").read_text(encoding="utf-8-sig")
        assert "프리마켓 매수" in log
        # 정규장이 열려도 프리마켓에서 산 종목은 '이전 장 잔여'로 정리하지 않음
        s = bot.clock.session("US")
        bot._leftovers("US", s, s.open + timedelta(minutes=1))
        assert "DMOA" in bot.sleeve("US").positions


def test_premarket_tick_runs_deep_cycle_and_brief(tmp_path):
    clock = VirtualClock(at(19, 0))
    with clock:
        bot = with_ext(make_demo_bot(tmp_path / "h", clock, DAY))
        bot.cfg.markets = ("US",)
        calls = []
        bot.agent.cycle = lambda *a, **k: calls.append(k.get("deep")) or AgentResult(True, data={"actions": []})
        bot.tick(clock.t)
        assert calls == ["pre"] and bot.sleeve("US").day == "2026-12-03"
        clock.t = at(23, 11)
        bot.tick(clock.t)
        assert bot.state.brief["US"]["day"] == "2026-12-03"    # 정규장 20분 전 브리핑은 그대로


def test_kr_aftermarket_local_guard_limit_sell_and_exit(tmp_path):
    clock = VirtualClock(at(16, 0))
    with clock:
        bot = with_ext(make_demo_bot(tmp_path / "h", clock, DAY))
        bot.broker.real = True                                    # 실거래처럼: 애프터는 서버 조건주문 대신 봇이 감시
        sold = []
        real_sell = bot.broker.sell
        bot.broker.sell = lambda code, qty, wait_sec=30, limit=None: sold.append(limit) or real_sell(code, qty, wait_sec, limit)
        bot.broker.holdings = lambda mk: {c: p.qty for c, p in bot.sleeve(mk).positions.items()}
        bot.broker.positions = lambda mk=None: {c: {"qty": p.qty} for c, p in bot.sleeve("KR").positions.items()}
        assert bot.ext_now("KR")[0] == "after" and bot.entry_window("KR")[0]
        buy(bot, "KR", "900001", clock.t)
        p = bot.sleeve("KR").positions["900001"]
        assert p.session == "after" and p.guard == "local" and p.orders == []
        clock.t = at(19, 46)
        p.entry = bot.m.last_price("900001") * 1.02              # 손실 중 → 손해 보고 팔지 않고 다음 날로
        bot._ext_tick("KR", "after", bot.ext_now("KR")[1], clock.t)
        assert "900001" in bot.sleeve("KR").positions and p.mode == "SWING" and not sold
        p.mode, p.entry = "DAY", bot.m.last_price("900001") * 0.98   # 수익 중 → 19:45 정리
        clock.t = at(19, 48)
        bot._ext_tick("KR", "after", bot.ext_now("KR")[1], clock.t)
    assert "900001" not in bot.sleeve("KR").positions
    assert sold and sold[-1] and sold[-1] < bot.m.last_price("900001")   # 시장가 대신 현재가 아래 지정가
    log = (bot.home / "실시간로그.txt").read_text(encoding="utf-8-sig")
    assert "🌙 다음 날로 | 국장" in log and "손해 보고 팔지 않음" in log


def test_a_grade_only_when_all_conditions_met(tmp_path):
    from kstock_bot.risk import Quote
    clock = VirtualClock(at(10, 0))
    with clock:
        bot = make_demo_bot(tmp_path / "h", clock, DAY)
        bot.tick(at(9, 59))
        bot.quote_facts = lambda sym: Quote(price=10_000.0, prev_close=9_900.0, atr_pct=0.05, dollar_volume=1e11,
                                            spread_pct=0.001, market_cap=5e12)
        bot._kr_cache = {"900005": (at(10, 0), {"외인_최근일_억": 12.0})}
        req = {"symbol": "900005", "limit": 10_000, "stop": 9_650, "tp1": 10_400, "tp2": 11_100, "risk": "a_grade"}
        weak = bot.plan_buy(dict(req, _source="정기판단", reason="Claude: x / Codex 승인: y"))
        assert weak.ok and weak.tier == "normal" and any("A급 조건 미달" in n for n in weak.notes)
        a = bot.plan_buy(dict(req, _source="조건부계획", reason="Claude: x / Codex 승인: y"))
        assert a.ok and a.tier == "a_grade" and a.risk_amount > weak.risk_amount



def test_status_line_says_what_is_next(tmp_path):
    clock = VirtualClock(at(15, 0))
    with clock:
        bot = with_ext(make_demo_bot(tmp_path / "h", clock, DAY))
        txt = bot.status_line()
    assert "봇 정상 동작 중" in txt and "14:30 이후 신규 진입 금지" in txt
    assert "정규장 마감 15:30 → 애프터마켓 ~20:00 (매수 15:45~19:00, 19:45 정리)" in txt
    assert "미장: 데이마켓 중 · 매수 가능" in txt


def test_deep_prompt_and_models(tmp_path):
    c = Council(tmp_path, Config().claude, Config().codex, None, claude_exe="x", codex_exe="y")
    p = c.cycle_prompt("US", "프리마켓 판단", {}, "규칙", False, deep="pre")
    assert "정규장 밖 (미장 프리마켓)" in p and "유상증자" in p and "갭" in p
    assert "effort=\"high\"" in " ".join(c.codex.command(tmp_path / "o", "high"))


def test_us_daymarket_buys_and_keeps_into_night(tmp_path):
    clock = VirtualClock(at(10, 10))
    with clock:
        bot = with_ext(make_demo_bot(tmp_path / "h", clock, DAY))
        assert bot.ext_now("US")[0] == "day"
        assert "10:30부터" in bot.entry_window("US")[1]
        clock.t = at(11, 0)
        res = buy(bot, "US", "DMOA", clock.t)                      # 거래대금은 전날 정규장 기준
        p = bot.sleeve("US").positions["DMOA"]
        assert p.session == "day" and p.risk == "very_high", res
        assert "한 번에 1종목" in bot.entry_window("US")[1]
        clock.t = at(18, 30)                                       # 프리마켓으로 넘어가도 1종목 제한 유지
        assert bot.ext_now("US")[0] == "pre" and not bot.entry_window("US")[0]
        s = bot.clock.session("US")
        bot._leftovers("US", s, s.open + timedelta(minutes=1))     # 정규장 시작: 낮에 산 것도 그날 것
        assert "DMOA" in bot.sleeve("US").positions


# ------------------------------------------------------------ 분봉 스캐너 → 바로 빠른 판단
def _bars(vols, closes):
    from kstock_bot.models import Candle
    t0 = at(10, 0)
    return [Candle(t0 + timedelta(minutes=i), c * 0.999, c * 1.001, c * 0.998, c, v)
            for i, (v, c) in enumerate(zip(vols, closes))]


def test_scan_bars_breakout_and_no_chase():
    from kstock_bot.scanner import scan_bars
    flat = [100.0] * 20
    assert scan_bars(_bars([1000] * 23, flat + [100.0] * 3)) is None                  # 거래량 없음
    sig = scan_bars(_bars([1000] * 20 + [4000] * 3, flat + [100.2, 100.5, 100.9]))
    assert sig and "고점 돌파" in sig and "4.0배" in sig
    assert scan_bars(_bars([1000] * 20 + [4000] * 3, flat + [102, 104, 106])) is None  # 이미 6% 급등 → 추격 안 함


def test_signal_triggers_quick_cycle_with_throttle(tmp_path):
    clock = VirtualClock(at(10, 0))
    with clock:
        bot = make_demo_bot(tmp_path / "h", clock, DAY)
        bot.cfg.markets = ("KR",)
        calls = []
        bot.agent.cycle = lambda *a, **k: calls.append((k.get("quick"), a[2].get("signals"))) or \
            AgentResult(True, data={"actions": []})
        bot.scan = lambda mk, now=None: [{"symbol": "900001", "name": "데모로봇", "signal": "거래량 3.0배 + 직전 20분 고점 돌파"}]
        bot.tick(at(10, 0))
        assert calls and calls[0][0] is True and calls[0][1][0]["symbol"] == "900001"
        bot.next_cycle["KR"] = at(11, 0)                         # 정기 판단은 아직
        bot.tick(at(10, 1))                                      # 3분 간격 전에는 다시 안 함
        assert len(calls) == 1
        bot.tick(at(10, 4))
        assert len(calls) == 2
        log = (bot.home / "실시간로그.txt").read_text(encoding="utf-8-sig")
        assert "⚡ 분봉 신호 빠른 판단: 데모로봇 거래량 3.0배" in log


def test_quick_prompt(tmp_path):
    c = Council(tmp_path, Config().claude, Config().codex, None, claude_exe="x", codex_exe="y")
    p = c.cycle_prompt("KR", "신호", {"signals": [{"symbol": "900001", "name": "데모로봇", "signal": "돌파"}]},
                       "규칙", False, quick=True)
    assert "분봉 신호 — 빠르게" in p and p.count('"symbol":"900001","name":"데모로봇","signal":"돌파"') == 1 and "도구는 4번 이내, 150초" in p


def test_low_volatility_rejected_unless_big_move(tmp_path):
    from kstock_bot.risk import Quote
    clock = VirtualClock(at(10, 0))
    with clock:
        bot = make_demo_bot(tmp_path / "h", clock, DAY)
        q = Quote(price=100.0, prev_close=99.8, atr_pct=0.011, dollar_volume=1e9, spread_pct=0.0001)
        bot.quote_facts = lambda sym: q
        p = bot.plan_buy({"symbol": "900001", "limit": 100, "stop": 98, "tp1": 102, "tp2": 104})
        assert not p.ok and "변동성이 너무 낮음" in p.reason
        q.prev_close = 96.0                                        # 오늘 +4% → 큰 이슈로 허용
        assert bot.plan_buy({"symbol": "900001", "limit": 100, "stop": 98, "tp1": 102, "tp2": 104}).ok


def test_start_kicks_claude_immediately(tmp_path):
    clock = VirtualClock(at(10, 0))
    with clock:
        bot = make_demo_bot(tmp_path / "h", clock, DAY)
        bot.cfg.markets = ("KR",)
        calls = []
        bot.agent.cycle = lambda *a, **k: calls.append(a[1]) or AgentResult(True, data={"actions": []})
        bot.cfg.scan.enabled = False

        class Stop(Exception):
            pass
        n = []

        def sleep(sec):
            n.append(sec)
            if len(n) >= 1:
                raise Stop
        try:
            bot.run_forever(sleep=sleep)
        except Stop:
            pass
    assert calls and calls[0] == "장중 판단"
    log = (bot.home / "실시간로그.txt").read_text(encoding="utf-8-sig")
    assert "켜자마자 판단 시작: 국장" in log


# ------------------------------------------------------------ 조건부 계획: AI 가 미리 → 봇이 돌파 순간 바로 매수
def test_plan_registers_then_bot_buys_on_breakout(tmp_path):
    from kstock_bot.models import Candle
    clock = VirtualClock(at(10, 0))
    with clock:
        bot = make_demo_bot(tmp_path / "h", clock, DAY)
        p = bot.m.last_price("900003")
        plan = {"symbol": "900003", "trigger": p * 1.01, "limit": p * 1.013, "stop": p * 0.99, "tp1": p * 1.035,
                "tp2": p * 1.06, "valid_min": 30, "reason": "전고점 돌파 대기"}
        res = bot.apply_cycle("KR", AgentResult(True, data={"summary": "s", "actions": [], "plans": [plan]}, model="t"))
        assert any("조건부 계획 데모반도체(900003)" in r for r in res) and "900003" in bot.plans["KR"]
        log = (bot.home / "실시간로그.txt").read_text(encoding="utf-8-sig")
        assert "📋 조건부  데모반도체(900003)" in log
        t0 = at(9, 35)
        quiet = [Candle(t0 + timedelta(minutes=i), p, p, p, p, 1000) for i in range(22)]
        bot.m.minutes = lambda sym, n=120: quiet
        bot.check_plans("KR", at(10, 1))                           # 아직 돌파 전 → 안 삼
        assert "900003" not in bot.sleeve("KR").positions
        q = p * 1.012
        spike = quiet + [Candle(t0 + timedelta(minutes=22 + i), q, q, q, q, 5000) for i in range(3)]
        bot.m.minutes = lambda sym, n=120: spike
        real_qf = bot.quote_facts

        def qf(sym):
            x = real_qf(sym)
            x.price = q
            return x
        bot.quote_facts = qf
        real_buy = bot.broker.buy
        bot.broker.buy = lambda code, qty, limit, wait_sec=30: real_buy(code, qty, limit, wait_sec) or \
            __import__("kstock_bot.models", fromlist=["Fill"]).Fill("BUY", code, qty, limit, 0, qty * limit, "", "KR")
        bot.check_plans("KR", at(10, 2))
        assert "900003" in bot.sleeve("KR").positions and "900003" not in bot.plans["KR"]
        log = (bot.home / "실시간로그.txt").read_text(encoding="utf-8-sig")
        assert "🎯 [국장 조건부 매수] 데모반도체(900003)" in log


def test_codex_reviews_plans_too():
    from kstock_bot.consensus import apply_review
    out, notes = apply_review([{"action": "PLAN", "symbol": "900003", "trigger": 100, "limit": 101, "stop": 98,
                                "tp1": 104, "tp2": 106, "reason": "r"}],
                              [{"symbol": "900003", "action": "PLAN", "approve": True, "reason": "ok", "trigger": 100.5,
                                "stop": 98.5}])
    assert out[0]["action"] == "PLAN" and out[0]["trigger"] == 100.5 and out[0]["stop"] == 98.5
    assert "PLAN 900003: Codex 승인" in notes[0]


def test_kr_candidates_carry_volume_and_flows(tmp_path):
    clock = VirtualClock(at(10, 0))
    with clock:
        bot = make_demo_bot(tmp_path / "h", clock, DAY)
        bot.cfg.kr.min_amount = 0                                  # 데모 종목은 거래대금이 작음
        c = [x for x in bot.candidates("KR") if x["symbol"] == "900001"][0]
    assert "거래대금_억" in c and "거래량_20일평균대비" in c
    assert "외인_최근일_억" in c and "기관_5일_억" in c and any("외인순매수" in t for t in c["tags"])


# ------------------------------------------------------------ 승률 보강: 쿨다운 · 장 분위기 · 일정 · 진입 확인 · 전체 2%
def test_loss_streak_cooldown(tmp_path):
    from kstock_bot.brackets import Exit
    from kstock_bot.models import Fill, Position
    clock = VirtualClock(at(10, 0))
    with clock:
        bot = make_demo_bot(tmp_path / "h", clock, DAY)
        bot.tick(at(9, 59))
        sl = bot.sleeve("KR")
        for code in ("900001", "900003"):
            sl.positions[code] = Position(code, code, 10_000, 10, 9_800, 10_200, 10_400, at(9, 30).isoformat(),
                                          cost_basis=10_000, market="KR")
            bot._record_exit("KR", code, Exit("STOP", Fill("SELL", code, 10, 9_800, 0, 98_000, "", "KR")), "손절")
        ok, why = bot.entry_window("KR", at(10, 1))
        assert not ok and "연속 손절 2번" in why and "10:45까지" in why
        assert bot.entry_window("KR", at(10, 46))[0]


def test_regime_weak_halves_and_bad_blocks(tmp_path):
    clock = VirtualClock(at(10, 0))
    with clock:
        bot = make_demo_bot(tmp_path / "h", clock, DAY)
        bot.tick(at(9, 59))
        bot.m.index_change = lambda ix: -0.012
        bot._regime = {}
        p = bot.plan_buy({"symbol": "900001", "limit": bot.m.last_price("900001"),
                          "stop": bot.m.last_price("900001") * 0.98, "tp1": bot.m.last_price("900001") * 1.04,
                          "tp2": bot.m.last_price("900001") * 1.06})
        assert (not p.ok) or (p.tier in ("high", "very_high") and any("장 분위기 약함" in n for n in p.notes))
        bot.m.index_change = lambda ix: -0.025
        bot._regime = {}
        ok, why = bot.entry_window("KR")
        assert not ok and "장 분위기 나쁨" in why


def test_event_blocks_entries(tmp_path):
    clock = VirtualClock(at(10, 0))
    with clock:
        bot = make_demo_bot(tmp_path / "h", clock, DAY)
        bot.state.brief["KR"] = {"day": "2026-12-03", "events": [{"time": "2026-12-03 10:10", "name": "금통위 금리 발표"}]}
        ok, why = bot.entry_window("KR", at(10, 0))
        assert not ok and "금통위 금리 발표 (10:10) 전후 20분" in why
        assert bot.entry_window("KR", at(10, 40))[0]


def test_entry_check_vwap_and_resistance(tmp_path):
    from kstock_bot.risk import BuyPlan, Quote
    clock = VirtualClock(at(10, 0))
    with clock:
        bot = make_demo_bot(tmp_path / "h", clock, DAY)
        plan = BuyPlan(True, symbol="X", market="KR", limit=10_000, tp1=10_300)
        assert "VWAP" in bot._entry_check("KR", Quote(10_000, vwap=10_100), plan)
        assert "바로 위 저항 당일 고점" in bot._entry_check("KR", Quote(10_000, day_high=10_080), plan)
        assert bot._entry_check("KR", Quote(10_000, day_high=10_020), plan) == ""     # 고점 바로 밑 = 돌파 시도
        assert bot._entry_check("KR", Quote(10_000, prev_high=10_250), plan) == ""   # 1차 익절 근처면 괜찮음


def test_total_seed_target_two_percent(tmp_path):
    clock = VirtualClock(at(10, 0))
    with clock:
        bot = make_demo_bot(tmp_path / "h", clock, DAY)
        bot.tick(at(9, 59))
        kr = bot.sleeve("KR")
        kr.start_budget = 2_000_000
        us = bot.sleeve("US")
        us.start_budget = 1_000_000 / 1400
        kr.realized_today = 45_000                       # 국장 +2.25% → 전체 +1.5% (아직 목표 아님)
        bot._update_day("KR", {})
        assert not kr.target_hit
        kr.realized_today = 62_000                       # 전체 3,000,000 의 +2.07%
        bot._update_day("KR", {})
        assert kr.target_hit and us.target_hit
        kr.realized_today = 25_000                       # 전체 +0.83% → 번 돈 지키기
        bot._update_day("KR", {})
        assert "번 돈" in kr.halted and "번 돈" in us.halted


def test_regime_is_relative_to_recent_index_volatility(tmp_path):
    clock = VirtualClock(at(10, 0))
    with clock:
        bot = make_demo_bot(tmp_path / "h", clock, DAY)
        closes = []
        x = 1000.0
        for i in range(21):                                         # 요즘 하루 ±3% 씩 움직이는 거친 장
            x *= 1.03 if i % 2 else 0.97
            closes.append(x)
        bot.m.index_closes = lambda ix, n=21: closes
        bot.m.index_change = lambda ix: -0.04                       # 오늘 -4%: 평소의 1.3배 → 절반만
        bot._regime = {}
        lv, txt = bot.regime("KR")
        assert lv == "weak" and "평소 하루 ±3.0%" in txt
        bot.m.index_change = lambda ix: -0.025                      # -2.5%: 이 장에선 보통 → 그대로
        bot._regime = {}
        assert bot.regime("KR")[0] == "ok"
        bot.m.index_change = lambda ix: -0.065                      # -6.5%: 2배 넘음 → 중단
        bot._regime = {}
        assert bot.regime("KR")[0] == "bad"


# ------------------------------------------------------------ 매매일지 · 분석용 zip · 알림 문구
def test_journal_export_and_readable_exit_titles(tmp_path):
    import zipfile
    from kstock_bot.brackets import Exit
    from kstock_bot.journal import export
    from kstock_bot.models import Fill, Position
    clock = VirtualClock(at(10, 0))
    with clock:
        bot = make_demo_bot(tmp_path / "h", clock, DAY)
        sl = bot.sleeve("KR")
        sl.positions["900001"] = Position("900001", "데모로봇", 10_000, 10, 10_150, 10_200, 10_400, at(9, 30).isoformat(),
                                          cost_basis=10_000, market="KR", tp1_done=True)
        bot.journal.write({"type": "entry", "market": "KR", "symbol": "900001", "qty": 10, "price": 10_000,
                           "source": "조건부계획", "tier": "normal"})
        bot._record_exit("KR", "900001", Exit("STOP", Fill("SELL", "900001", 10, 10_150, 0, 101_500, "", "KR")), "손절가")
        out = export(bot.home, 14, Config())
    log = (bot.home / "실시간로그.txt").read_text(encoding="utf-8-sig")
    assert "💰 수익 확정 (따라 올린 손절가) | 국장 데모로봇(900001)" in log and "🔴 손절" not in log
    assert "900001" not in sl.stopped_today                          # 수익 정리는 '오늘 손절 종목'이 아님
    with zipfile.ZipFile(out) as z:
        names = z.namelist()
        assert {"요약.txt", "거래별.json", "매매일지.jsonl", "설정.json", "실시간로그.txt"} <= set(names)
        s = z.read("요약.txt").decode("utf-8")
    assert "끝난 거래 1건 · 승률 100%" in s and "조건부계획" in s



def test_momentum_score_prefers_movers_over_big_caps():
    from kstock_bot.bot import Bot
    from kstock_bot.config import kr_sleeve
    sc = kr_sleeve()
    big = {"change": 0.004, "tags": ["거래대금상위", "외인순매수300억"], "_mcap": 400e12}
    mover = {"change": 0.08, "tags": ["거래량상위", "상승률상위"], "_mcap": 0.5e12}
    assert Bot._momentum_score(mover, sc) > Bot._momentum_score(big, sc)
    big_news = dict(big, change=0.05)                              # 대형주도 큰 재료(±3%)면 감점 없음
    assert Bot._momentum_score(big_news, sc) > Bot._momentum_score(big, sc)


def test_volatile_stock_gets_wider_stop_but_same_money_at_risk(tmp_path):
    from kstock_bot.risk import Quote
    clock = VirtualClock(at(10, 0))
    with clock:
        bot = make_demo_bot(tmp_path / "h", clock, DAY)
        bot.tick(at(9, 59))
        base = dict(price=10_000.0, prev_close=9_500.0, atr_pct=0.06, dollar_volume=1e11, spread_pct=0.001,
                    market_cap=5e11)
        bot.quote_facts = lambda sym: Quote(**base, atr5_pct=0.02)                  # 5분봉 진폭 2% → 상한 6%
        req = {"symbol": "900005", "limit": 10_000, "stop": 9_450, "tp1": 10_200, "tp2": 10_800}
        p = bot.plan_buy(req)
        assert p.ok and p.stop == 9_450 and p.tier == "high", (p.reason, p.notes)   # 5.5% 손절 그대로 (상한 넓어짐)
        assert p.tp1 >= 10_550 and any("손익비" in n for n in p.notes)              # 1차 익절 ≥ 손절폭
        assert p.risk_amount <= 2_000_000 * 0.01 + 1        # 최소 금액(12%)을 맞춰도 잃는 돈은 '보통' 1회 한도 안
        bot.quote_facts = lambda sym: Quote(**base, atr5_pct=0.004)                 # 조용한 종목은 기본 상한 3.5%
        p2 = bot.plan_buy(req)
        assert p2.ok and p2.stop > 9_600


def test_scalp_preset_many_small_positions_capped_total_risk(tmp_path):
    from kstock_bot.config import apply_scalp
    from kstock_bot.risk import Quote
    cfg = apply_scalp(Config())
    assert cfg.strategy == "scalp" and cfg.kr.max_positions == 6 and cfg.kr.max_open_risk == 0.04
    assert cfg.kr.tp1_fraction == 0.5 and cfg.kr.min_reward_r == 2.0 and cfg.scan.every_sec == 30
    clock = VirtualClock(at(10, 0))
    with clock:
        bot = make_demo_bot(tmp_path / "h", clock, DAY, cfg=cfg)
        bot.tick(at(9, 59))
        bot.quote_facts = lambda sym: Quote(price=10_000.0, prev_close=9_900.0, atr_pct=0.05, dollar_volume=1e11,
                                            spread_pct=0.001, market_cap=5e12)
        p = bot.plan_buy({"symbol": "900005", "limit": 10_000, "stop": 9_800, "tp1": 10_200, "tp2": 10_400})
        assert p.ok and p.risk_amount <= 2_000_000 * 0.01 + 1 and p.tp2 >= 10_400 and p.tp1_qty == p.qty // 2
        assert p.notional >= 2_000_000 * 0.12                      # 너무 작게 안 삼
        assert "[초단타 모드]" in bot.rules_text("KR")



def test_too_small_position_is_skipped_when_min_size_needs_too_much_risk(tmp_path):
    from kstock_bot.risk import Quote
    clock = VirtualClock(at(10, 0))
    with clock:
        bot = make_demo_bot(tmp_path / "h", clock, DAY)
        bot.tick(at(9, 59))
        bot.cfg.kr.min_notional_pct = 0.30                         # 최소 60만원 → 손절 6% 면 3.6만원 손실 > 1회 한도 2만원
        bot.quote_facts = lambda sym: Quote(price=10_000.0, prev_close=9_400.0, atr_pct=0.08, dollar_volume=1e11,
                                            spread_pct=0.001, market_cap=5e11, atr5_pct=0.03)
        p = bot.plan_buy({"symbol": "900005", "limit": 10_000, "stop": 9_400, "tp1": 11_000, "tp2": 12_000,
                          "risk": "very_high"})
        assert not p.ok and "최소" in p.reason and "수수료" in p.reason
