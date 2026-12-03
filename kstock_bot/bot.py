"""스케줄 + 실행. PC에서 켜두면 평일 08:00부터 알아서 돈다.

모의(--test)와 실거래는 '브로커'만 다르다. 시세·판단·손절/익절 규칙은 완전히 같다.
"""
import time as _time
from datetime import date, datetime, timedelta
from pathlib import Path
from typing import Dict, List

from . import news
from .collector import collect_day
from .config import Config
from .judge import ClaudeJudge
from .ledger import Ledger
from .models import Position, Signal, WatchItem
from .net import now_kst
from .notify import Notifier, format_decision, format_signal
from .risk import PortfolioState, position_size
from .strategy import (intraday_signal, manage_position, screen_daily, swing_decision,
                       swing_expired, take_profits, tp1_qty)

# 토스 장 운영 정보를 못 받을 때만 쓰는 예비 휴장일 목록
HOLIDAYS = {"2026-12-25", "2026-12-31", "2027-01-01"}


def _hm(s: str, day: date) -> datetime:
    h, m = map(int, s.split(":"))
    return datetime.combine(day, datetime.min.time()).replace(hour=h, minute=m)


class Bot:
    def __init__(self, market, broker, cfg: Config, home: Path, judge: ClaudeJudge = None, title: str = ""):
        self.m, self.broker, self.cfg, self.home = market, broker, cfg, home
        home.mkdir(parents=True, exist_ok=True)
        self.state_path = home / "state.json"
        self.notify = Notifier(home)
        self.state = PortfolioState.load(self.state_path)
        self.ledger = Ledger(home, cfg.risk.capital, title or ("실거래" if broker.real else "모의투자 (가짜돈)"))
        self.judge = judge or ClaudeJudge(home, enabled=False)
        self.watch: Dict[str, WatchItem] = {}
        self.liquid: List[str] = []          # 분봉 저장 대상 (거래대금이 어느 정도 있는 종목)
        self.done: set = set()
        self._open_day: Dict[date, bool] = {}

    # ------------------------------------------------------------ 장전
    def premarket(self) -> List[WatchItem]:
        items, liquid = [], []
        uni = self.m.universe()
        print(f"[{now_kst():%H:%M}] 장전 분석: {len(uni)}종목 일봉 확인 중...", flush=True)
        for info in uni:
            try:
                daily = self.m.daily_candles(info.code, 80)
            except Exception as e:
                print(f"  ({info.code} 일봉 실패: {e})")
                continue
            if len(daily) >= 20 and sum(c.value for c in daily[-20:]) / 20 >= self.cfg.universe.min_avg_value / 2:
                liquid.append(info.code)
            w = screen_daily(info, daily, self.cfg)
            if w:
                items.append(w)
        self.liquid = liquid
        ranked = sorted(items, key=lambda w: w.score, reverse=True)
        wl = []
        for w in ranked:                           # 투자경고·과열·거래정지 종목 제외
            if len(wl) >= self.cfg.universe.watchlist_size:
                break
            try:
                if getattr(self.m, "is_tradable_now", lambda c: True)(w.code):
                    wl.append(w)
            except Exception:
                wl.append(w)
        self.watch = {w.code: w for w in wl}
        lines = [f"{i + 1}. {w.name}({w.code}) 전일 {w.prev_close:,.0f} · 점수 {w.score:.2f}" for i, w in enumerate(wl)]
        self.notify.send(f"📋 [장전 관심종목 {len(wl)}개]\n" + ("\n".join(lines) or "조건 맞는 종목 없음")
                         + f"\n{self.cfg.time.first_entry}부터 {self.cfg.time.scan_interval_min}분마다 진입 타이밍을 확인합니다.")
        return wl

    # ------------------------------------------------------------ 장중 스캔
    def scan(self) -> List[Signal]:
        if not self.watch:
            self.premarket()
        ok, why = self.state.can_enter(self.cfg)
        if not ok:
            print(f"[{now_kst():%H:%M}] 스캔 건너뜀: {why}", flush=True)
            return []
        idx = {mk: self.m.index_change(mk) for mk in ("KOSPI", "KOSDAQ")}
        cash = self.broker.cash()
        signals = []
        for w in self.watch.values():
            if w.code in self.state.positions or w.code in self.state.alerted_today:
                continue
            try:
                s = intraday_signal(w, self.m.intraday_candles(w.code, 5), idx.get(w.market, 0.0), self.cfg, cash)
            except Exception as e:
                print(f"  ({w.code} 분봉 실패: {e})")
                continue
            if s:
                signals.append(s)
        market_txt = f"KOSPI {idx['KOSPI']:+.2%}, KOSDAQ {idx['KOSDAQ']:+.2%}"
        if not signals:
            print(f"[{now_kst():%H:%M}] 스캔 완료: 진입 조건 맞는 종목 없음 ({market_txt})", flush=True)
            return []

        free = self.cfg.risk.max_positions - len(self.state.positions)
        candidates = signals[: free + 2]          # Claude가 하나 거절해도 다음 후보로 넘어갈 수 있게
        verdict = self.judge.review(candidates, market_txt, self._context(candidates)) if self.judge.available \
            else {s.code: (True, "") for s in candidates}
        entered = []
        for s in candidates:
            self.state.alerted_today.append(s.code)
            approve, why = verdict.get(s.code, (True, ""))
            if not approve:
                self.notify.send(f"🚫 [Claude 거절] {s.name}({s.code}) {s.setup} @ {s.price:,.0f}\n이유: {why}")
                continue
            if free <= 0:
                break
            if self._enter(s, why):
                entered.append(s)
                free -= 1
        self._save()
        return entered

    def _context(self, signals: List[Signal]) -> Dict[str, dict]:
        ctx = {}
        for s in signals:
            c = {"news": news.headlines(s.code)}
            try:
                c["flows"] = self.m.flows(s.code, 5) if hasattr(self.m, "flows") else None
                c["warnings"] = self.m.warnings(s.code) if hasattr(self.m, "warnings") else None
                c["closes"] = [round(x.close) for x in self.m.daily_candles(s.code, 5)]
            except Exception as e:
                c["error"] = str(e)[:100]
            ctx[s.code] = c
        return ctx

    def _enter(self, s: Signal, claude_reason: str) -> bool:
        qty = min(s.qty, position_size(s.entry_high, s.stop, self.cfg, self.broker.cash()))
        if qty <= 0:
            return False
        try:
            fill = self.broker.buy(s.code, qty, int(s.entry_high))
        except Exception as e:
            self.notify.send(f"⚠️ 매수 주문 실패 {s.name}({s.code}): {e}")
            return False
        if not fill:
            self.notify.send(f"⏭️ {s.name}({s.code}) 가격이 추격 금지선({s.entry_high:,.0f})을 넘어서 매수 안 함")
            return False
        tp1, tp2 = take_profits(fill.price, s.stop, self.cfg)
        self.state.positions[s.code] = Position(
            s.code, s.name, fill.price, fill.qty, s.stop, tp1, tp2, now_kst().isoformat(timespec="minutes"),
            cost_basis=fill.net / fill.qty)
        reason = s.setup + (f" · Claude: {claude_reason}" if claude_reason else "")
        self.ledger.record(fill, s.name, reason)
        s.qty, s.tp1, s.tp2 = fill.qty, tp1, tp2
        tag = "실거래 체결" if self.broker.real else "가상 체결"
        self.notify.send(format_signal(s, base=fill.price) + f"\n✅ {tag}: {fill.qty}주 × {fill.price:,.0f}원 (비용 {fill.cost:,.0f}원)")
        self._balance()
        return True

    # ------------------------------------------------------------ 보유 감시 (매 틱)
    def monitor(self) -> None:
        if not self.state.positions:
            return
        prices = self.m.last_prices(list(self.state.positions))
        for code, p in list(self.state.positions.items()):
            if code not in prices or prices[code] <= 0:
                continue
            d = manage_position(p, prices[code], self.cfg)
            if d.action == "HOLD":
                continue
            qty = tp1_qty(p.qty, self.cfg) if d.action == "SELL_HALF" else p.qty
            if self._exit(code, qty, d.reason, format_decision(p.name, d)) and d.action == "SELL_HALF" \
                    and code in self.state.positions:
                p.tp1_done, p.stop = True, d.new_stop
        self._save()

    def _exit(self, code: str, qty: int, reason: str, message: str = None) -> bool:
        p = self.state.positions[code]
        try:
            fill = self.broker.sell(code, qty)
        except Exception as e:
            self.notify.send(f"⚠️ 매도 주문 실패 {p.name}({code}): {e} → 다음 확인 때 다시 시도")
            return False
        if not fill:
            self.notify.send(f"⚠️ 매도 체결 안 됨 {p.name}({code}) → 다음 확인 때 다시 시도")
            return False
        name = p.name
        pnl = self.state.record_exit(code, fill.qty, fill.net)
        self.ledger.record(fill, name, reason, pnl)
        self.notify.send((message or f"🔴 [매도] {name}({code}) {reason}")
                         + f"\n체결 {fill.qty}주 × {fill.price:,.0f}원 → 손익 {pnl:+,.0f}원")
        self._balance()
        return True

    # ------------------------------------------------------------ 15:00 / 15:15
    def swing_check(self) -> None:
        idx = {mk: self.m.index_change(mk) for mk in ("KOSPI", "KOSDAQ")}
        for code, p in list(self.state.positions.items()):
            if p.mode == "SWING":
                if swing_expired(p, self.cfg):
                    self._exit(code, p.qty, f"스윙 {p.swing_days}일 보유 기한")
                continue
            market = self.watch[code].market if code in self.watch else "KOSPI"
            d = swing_decision(p, self.m.intraday_candles(code, 5), self.m.daily_candles(code, 60),
                               idx.get(market, 0.0), self.cfg)
            if d.action == "SWING":
                p.mode, p.stop = "SWING", d.new_stop
                self.notify.send(format_decision(p.name, d))
            else:
                self._exit(code, p.qty, d.reason, format_decision(p.name, d))
        self._save()

    def force_exit(self) -> None:
        for code, p in list(self.state.positions.items()):
            if p.mode == "DAY":
                self._exit(code, p.qty, "데이트레이딩 정리 시한 15:15")
        self._save()

    def summary(self) -> None:
        self.notify.send("📊 [오늘 마감]\n" + self._balance())

    def collect(self) -> None:
        codes = sorted(set(self.liquid) | set(self.watch) | set(self.state.positions))
        if not codes:
            return
        n = collect_day(self.m, codes, self.home.parent)   # 모의/실거래가 같은 분봉 폴더를 공유
        print(f"[{now_kst():%H:%M}] 분봉 저장: {n}/{len(codes)}종목 → {self.home.parent / 'minute'}", flush=True)

    # ------------------------------------------------------------ 공통
    def _balance(self) -> str:
        try:
            prices = self.m.last_prices(list(self.state.positions)) if self.state.positions else {}
        except Exception:
            prices = {}
        return self.ledger.write_balance(self.broker.cash(), self.state.positions, prices)

    def _save(self) -> None:
        self.state.save(self.state_path)

    def reconcile(self) -> None:
        """재시작 시: 봇이 기억하는 보유와 실제(또는 가상) 계좌 보유를 맞춘다. 봇이 산 종목만 관리."""
        held = self.broker.holdings()
        for code, p in list(self.state.positions.items()):
            have = held.get(code, 0)
            if have <= 0:
                self.notify.send(f"ℹ️ {p.name}({code}) 계좌에 없음 → 봇 관리 목록에서 제외 (직접 매도하셨나요?)")
                del self.state.positions[code]
            elif have < p.qty:
                p.qty = have
        self._save()

    # ------------------------------------------------------------ 스케줄
    def jobs_for(self, day: date) -> List[tuple]:
        t = self.cfg.time
        jobs = [(_hm(x, day), "premarket") for x in t.premarket_runs]
        cur, last = _hm(t.first_entry, day), _hm(t.last_entry, day)
        while cur <= last:
            jobs.append((cur, "scan"))
            cur += timedelta(minutes=t.scan_interval_min)
        jobs += [(_hm(t.swing_decision, day), "swing_check"), (_hm(t.force_exit, day), "force_exit"),
                 (_hm("15:40", day), "summary"), (_hm("15:50", day), "collect")]
        return sorted(jobs)

    @staticmethod
    def is_trading_day(day: date) -> bool:
        return day.weekday() < 5 and day.isoformat() not in HOLIDAYS

    def _market_open_today(self, day: date) -> bool:
        if not self.is_trading_day(day):
            return False
        if day not in self._open_day:
            try:
                self._open_day[day] = self.m.is_open_day() if hasattr(self.m, "is_open_day") else True
            except Exception:
                self._open_day[day] = True
        return self._open_day[day]

    def tick(self, now: datetime) -> None:
        day = now.date()
        if not self._market_open_today(day):
            return
        if self.state.day != day.isoformat():
            self.state.new_day(day.isoformat())
            self.watch = {}
            self._save()
        for at, job in self.jobs_for(day):
            key = f"{day}-{at:%H%M}-{job}"
            window = 30 if job == "collect" else 15
            if key in self.done or not (at <= now < at + timedelta(minutes=window)):
                continue
            self.done.add(key)
            try:
                getattr(self, job)()
            except Exception as e:
                self.notify.send(f"⚠️ {job} 실행 오류: {e}")
        t = self.cfg.time
        if self.state.positions and _hm(t.market_open, day) <= now <= _hm(t.market_close, day):
            try:
                self.monitor()   # 손절/익절은 30분이 아니라 매 틱마다 확인
            except Exception as e:
                print(f"(감시 오류: {e})", flush=True)

    def run_forever(self) -> None:
        self.reconcile()
        mode = "⚠️ 실거래 (토스증권 실제 계좌)" if self.broker.real else "🧪 모의투자 (가짜돈, 실제 주문 없음)"
        self.notify.send(f"🤖 국장 봇 시작\n모드: {mode}\n시세: {self.m.name}\nClaude 판단: {self.judge.status}\n"
                         f"자금 기준: {self.cfg.risk.capital:,}원 · 동시 {self.cfg.risk.max_positions}종목 · "
                         f"1차익절 +{self.cfg.risk.tp1_pct:.1%}\n장부: {self.ledger.balance}")
        self._balance()
        while True:
            now = now_kst()
            self.tick(now)
            busy = self.state.positions and now.hour * 100 + now.minute < 1531
            _time.sleep(15 if busy else 30)
