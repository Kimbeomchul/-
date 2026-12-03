"""데모 / 통합 테스트: 가짜 시세 + 가상 시계 + 정해진 시나리오로 판단하는 가짜 판단자.

  python -m kstock_bot --demo

토스 키·Claude 없이 하루 흐름을 몇 초 만에 돌려본다:
  국장 08:40 브리핑 → 09:15 매수 → 1차 익절 → 손절가 본전 → 본전 손절 / 두 번째 종목 1·2차 익절 → 15:15 정리
  미장 23:45 소형주 '아주 위험' 소액 매수 → 손절 / 두 번째 종목 1차 익절 → 마감 10분 전 정리
"""
import sys
import tempfile
from datetime import datetime, time, timedelta
from pathlib import Path

from .agent import AgentResult
from .net import now_kst


class VirtualClock:
    """kstock_bot 안의 now_kst() 를 가상 시각으로 바꿔치기 (with 블록 안에서만)."""

    def __init__(self, start: datetime):
        self.t = start
        self._saved = []

    def now(self) -> datetime:
        return self.t

    def sleep(self, sec: float) -> None:
        self.t += timedelta(seconds=sec)

    def advance(self, **kw) -> None:
        self.t += timedelta(**kw)

    def __enter__(self) -> "VirtualClock":
        from . import (agent, bot, broker, collector, consensus, data, ledger, livelog, net, notify, risk,  # noqa: F401
                       sessions, strategy, tools, toss)
        for name, mod in list(sys.modules.items()):
            if name.startswith("kstock_bot") and callable(getattr(mod, "now_kst", None)):
                self._saved.append((mod, mod.now_kst))
                mod.now_kst = self.now
        return self

    def __exit__(self, *a) -> None:
        for mod, fn in self._saved:
            mod.now_kst = fn
        self._saved = []


class DemoAgent:
    """정해진 시나리오대로 답하는 가짜 판단자 (개장 후 몇 분에 어떤 종목을 살지)."""
    available = True
    cooldown_until = None
    status = "데모 판단자 (정해진 시나리오: 국장 2번 · 미장 2번 매수)"
    label = "데모 판단자"
    # (개장 후 분, 종목, 손절폭, 1차 익절, 2차 익절, 위험 등급, 근거)
    PLAN = {"KR": [(15, "900001", 0.018, 0.015, 0.03, "normal", "외국인 순매수 1위 + VWAP 위 첫 눌림"),
                   (90, "900003", 0.015, 0.015, 0.03, "normal", "기관 순매수 + 횡보 후 거래량 실린 돌파")],
            "US": [(15, "DMOB", 0.03, 0.025, 0.05, "high", "개장 급등 후 첫 눌림 (소형주라 소액)"),
                   (60, "DMOA", 0.02, 0.025, 0.05, "normal", "QQQ 강세 + 고점 돌파")]}

    def __init__(self, market):
        self.m = market
        self.bought = set()
        self.calls = []

    def cooling(self, now=None) -> bool:
        return False

    def brief(self, market, snapshot, open_at) -> AgentResult:
        watch = [{"symbol": p[1], "why": p[6]} for p in self.PLAN[market]]
        return AgentResult(True, data={"plan": f"(데모) {market} 오늘은 수급 좋은 종목 눌림만 노림", "watch": watch,
                                       "avoid": []}, model="demo", who="demo")

    def cycle(self, market, phase, snapshot, rules, closing=False, deep=None, quick=False) -> AgentResult:
        self.calls.append((now_kst(), market, closing))
        acc = snapshot.get("account") or {}
        held = {p["symbol"] for p in acc.get("positions", [])}
        o, _ = self.m.session_times(market)
        mins = (now_kst() - o).total_seconds() / 60
        acts = []
        if not closing and acc.get("can_buy"):
            for after, sym, sp, t1, t2, risk, why in self.PLAN[market]:
                if mins >= after and sym not in self.bought and sym not in held:
                    p = self.m.last_price(sym)
                    acts.append({"action": "BUY", "symbol": sym, "limit": p, "stop": p * (1 - sp), "tp1": p * (1 + t1),
                                 "tp2": p * (1 + t2), "risk": risk, "reason": why})
                    self.bought.add(sym)
                    break
        passed = [] if acts else [{"symbol": p[1], "reason": f"개장 후 {p[0]}분 시나리오 전 (아직 자리 아님)"}
                                  for p in self.PLAN[market] if p[1] not in self.bought][:2]
        return AgentResult(True, data={"summary": f"(데모) 개장 후 {mins:.0f}분", "actions": acts, "pass": passed},
                           model="demo", who="demo")


def make_demo_bot(home: Path, clock: VirtualClock, day=None, cfg=None):
    from .bot import Bot
    from .broker import PaperBroker
    from .config import Config
    from .data import DemoMarket
    cfg = cfg or Config()
    market = DemoMarket(day=day or clock.t.date(), clock=clock.now)
    usd = cfg.paper.usd_in_krw / market.fx_rate()
    broker = PaperBroker(market, home, cfg.paper.krw, usd, sleep=clock.sleep)
    bot = Bot(market, broker, cfg, home, DemoAgent(market), title="데모 (가짜 데이터)",
              paper_start=broker.start, async_agent=False)
    return bot


def run_until(bot, clock: VirtualClock, end: datetime, step_min: int = 1) -> None:
    while clock.t <= end:
        bot.tick(clock.t)
        clock.advance(minutes=step_min)


def run_demo(home: Path = None) -> Path:
    home = home or Path(tempfile.mkdtemp(prefix="kstock_demo_")) / "test"
    day = now_kst().date()
    clock = VirtualClock(datetime.combine(day, time(8, 30)))
    with clock:
        bot = make_demo_bot(home, clock, day)
        bot.notify.send("🎬 데모 시작 (가짜 시세 · 가상 시계 · 정해진 시나리오 판단자)\n" + bot.reconcile())
        run_until(bot, clock, datetime.combine(day, time(15, 45)))
        clock.t = datetime.combine(day, time(23, 0))
        run_until(bot, clock, datetime.combine(day + timedelta(days=1), time(6, 10)))
        print("\n" + bot.write_balance())
    print(f"\n데모 기록 폴더: {home}  (실시간로그.txt / 잔고.txt / 거래내역.txt)")
    return home
