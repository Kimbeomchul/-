"""스케줄 + 실행. PC에서 켜두면 국장(한국 낮)·미장(한국 밤)을 알아서 돈다. 휴장일은 건너뜀.

  장 시작 20분 전   Claude(Opus) 브리핑: 오늘 계획·관심 종목
  장중 N분마다      Claude(Sonnet) 판단: 시세·수급·뉴스를 보고 매수/매도/손절가 조정 → 봇이 위험 검사 후 실행
  매수 체결 즉시    손절·1차 익절·2차 익절 매도 주문을 토스 서버에 OCO 로 걸어둠 (모의는 흉내)
  1차 익절 체결     남은 물량 손절가를 본전으로 올려서 다시 걸기
  10~15초마다       체결 확인 · 오늘 손익 · 손실 한도/목표 확인
  국장 15:00        Claude 마감 판단 (정리 vs 스윙)  →  15:15 당일 포지션 정리
  미장 마감 10분 전  당일 및 승인 기한 만료 포지션 정리

모의(--test)와 실거래는 '브로커'만 다르다. 시세·판단·위험 규칙은 같다.
"""
import dataclasses
import threading
import time as _time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Dict, List, Optional

from .brackets import Exit, breakeven, net_exit_price, split_tp1
from .collector import collect_day
from .config import Config
from .journal import Journal
from .ledger import Ledger
from .livelog import ACT as ACT_NAME, opinion_block, symbols_in
from .models import Position
from .net import now_kst
from .notify import Notifier
from .px import ceil_px, currency_of, floor_px, fmt, market_of, money
from .scanner import scan_bars
from .risk import (TIER_NAMES, BotState, BuyPlan, Quote, SleeveState, _num, max_tier, norm_tier, parse_stamp, plan_adjust, plan_buy,
                   stamp)
from .sessions import Session, SessionClock, local_today
from .strategy import swing_decision

MK_NAME = {"KR": "국장", "US": "미장"}
EXT_NAME = {"day": "데이마켓", "pre": "프리마켓", "after": "애프터마켓"}
KIND_NAME = {"TP1": "1차 익절", "TP2": "2차 익절", "STOP": "손절", "EXIT": "정리"}


def _hm(s: str, day: datetime) -> datetime:
    h, m = map(int, s.split(":"))
    return day.replace(hour=h, minute=m, second=0, microsecond=0)


def us_single_stock(symbol: str, info: dict) -> bool:
    if symbol.upper() in ("SOXL", "SOXS"):
        return False
    return str(info.get("type") or "").upper() in {
        "STOCK", "COMMON_STOCK", "FOREIGN_STOCK", "ADR", "DEPOSITARY_RECEIPT",
    }


class Bot:
    def __init__(self, market, broker, cfg: Config, home: Path, agent=None, title: str = "",
                 paper_start: Optional[dict] = None, clock: SessionClock = None, async_agent: bool = True):
        self.m, self.broker, self.cfg, self.home = market, broker, cfg, home
        home.mkdir(parents=True, exist_ok=True)
        self.state_path = home / "state.json"
        self.state = BotState.load(self.state_path)
        title = title or ("실거래" if broker.real else "모의투자 (가짜돈)")
        self.notify = Notifier(home, title)
        self.ledger = Ledger(home, title, start=paper_start)
        self.journal = Journal(home)
        self.clock = clock or SessionClock(market, cfg.markets)
        self.agent = agent
        self.async_agent = async_agent
        self.lock = threading.RLock()
        self._job: Optional[threading.Thread] = None
        self._job_result = None
        self.next_cycle: Dict[str, datetime] = {}
        self.done: set = set()
        self.seen: Dict[str, set] = {"KR": set(), "US": set()}
        self._protect_retry: Dict[str, datetime] = {}
        self._next_sync: Dict[str, datetime] = {}
        self._exit_retry: Dict[str, datetime] = {}
        self._open_sessions: Dict[str, Session] = {}
        self._ext_entries: Dict[str, int] = {}
        self._last_beat: Optional[datetime] = None
        self._scan_next: Dict[str, datetime] = {}
        self._scan_cands: Dict[str, tuple] = {}
        self._sig_seen: Dict[str, datetime] = {}
        self._trig_times: Dict[str, List[datetime]] = {}
        self._kick: set = set()                    # 켜자마자 바로 판단할 시장
        self.plans: Dict[str, Dict[str, dict]] = {"KR": {}, "US": {}}   # 승인된 조건부 매수 계획

    # ================================================================ 기본 정보
    def sleeve(self, market: str) -> SleeveState:
        return self.state.sleeves.setdefault(market, SleeveState(market))

    def prices(self, market: str) -> Dict[str, float]:
        codes = list(self.sleeve(market).positions)
        if not codes:
            return {}
        try:
            return self.m.last_prices(codes)
        except Exception:
            return {}

    def fee(self, market: str) -> float:
        try:
            return float(self.broker.fee_rates().get(market, 0.00015 if market == "KR" else 0.001))
        except Exception:
            return 0.00015 if market == "KR" else 0.001

    def budget(self, market: str, prices: Dict[str, float] = None) -> tuple:
        """(운용 자금, 현금) — 해당 통화. 운용 자금 = (현금 + 봇 보유 평가) × use_pct"""
        prices = self.prices(market) if prices is None else prices
        cash = float(self.broker.cash(market))
        held = sum((prices.get(c) or p.entry) * p.qty for c, p in self.sleeve(market).positions.items())
        return (cash + held) * self.cfg.sleeve(market).use_pct, cash

    def _account_base(self):
        """미장 세션의 토스 KRW·USD 현금과 봇 외 보유분까지 합산한 추정 총자산(USD)."""
        sl = self.sleeve("US")
        if sl.account_base_usd > 0:
            return sl.account_base_usd
        total, fx = 0.0, self.fx()
        for mk in ("KR", "US"):
            amount = float(self.broker.cash(mk))
            holdings = self.broker.positions(mk)
            missing = [s for s, h in holdings.items() if h["qty"] and not h.get("price")]
            prices = self.m.last_prices(missing) if missing else {}
            for symbol, h in holdings.items():
                price = h.get("price") or prices.get(symbol)
                if h["qty"] and not price:
                    raise ValueError("총자산 산정용 보유 시세 미확인")
                amount += h["qty"] * (price or 0)
            if mk == "KR" and amount:
                if fx <= 0:
                    raise ValueError("총자산 산정용 환율 미확인")
                amount /= fx
            total += amount
        if total <= 0:
            raise ValueError("토스 총자산 확인 대기")
        sl.account_base_usd, sl.base_fx = total, fx
        return total

    def fx(self) -> float:
        try:
            return float(self.m.fx_rate()) if hasattr(self.m, "fx_rate") else 0.0
        except Exception:
            return 0.0

    def name(self, symbol: str) -> str:
        try:
            return self.m.names([symbol]).get(symbol, symbol) if hasattr(self.m, "names") else symbol
        except Exception:
            return symbol

    def names(self, symbols: List[str]) -> Dict[str, str]:
        """종목 이름 (보유 종목은 기억한 이름, 나머지는 한 번에 조회)."""
        out = {}
        for mk in ("KR", "US"):
            for code, p in self.sleeve(mk).positions.items():
                out[code] = p.name
        ask = [s for s in symbols if s and s not in out]
        if ask and hasattr(self.m, "names"):
            try:
                out.update({k: v for k, v in (self.m.names(ask) or {}).items() if v})
            except Exception:
                pass
        return out

    def ext_now(self, market: str, now: datetime = None):
        """미장 프리마켓 / 국장 애프터마켓 시간이고 켜져 있으면 ("pre"|"after", 세션)."""
        e = self.cfg.ext
        try:
            r = self.clock.ext_now(market, now)
        except Exception:
            return None
        on = {"day": e.us_daymarket, "pre": e.us_premarket, "after": e.kr_aftermarket}
        return r if r and on.get(r[0]) else None

    def _ext_positions(self, market: str) -> List[Position]:
        return [p for p in self.sleeve(market).positions.values() if p.session]

    def _ext_bounds(self, market: str, kind: str, s: Session) -> tuple:
        e = self.cfg.ext
        if kind == "day":
            return (s.day_open + timedelta(minutes=e.day_first_min),
                    s.day_close - timedelta(minutes=e.day_stop_before_end_min), None)
        if kind == "pre":
            return (s.pre_open + timedelta(minutes=e.us_first_min), s.open - timedelta(minutes=e.us_stop_before_open_min),
                    None)
        return (s.close + timedelta(minutes=e.kr_first_min),
                s.after_close - timedelta(minutes=e.kr_last_entry_before_end_min),
                s.after_close - timedelta(minutes=e.kr_exit_before_end_min))

    def _ext_entry_window(self, market: str, kind: str, s: Session, now: datetime) -> tuple:
        e = self.cfg.ext
        start, end, _ = self._ext_bounds(market, kind, s)
        name = EXT_NAME[kind]
        if now < start:
            return False, f"{name} 진입은 {start:%H:%M}부터 (초반엔 거래가 너무 적음)"
        if now > end:
            return False, f"{name} {end:%H:%M} 이후 신규 진입 금지"
        if len(self._ext_positions(market)) >= e.max_positions:
            return False, f"{name}은 한 번에 {e.max_positions}종목만 (보유 중인 종목 정리 후 다음 종목)"
        if self._ext_entries.get(f"{market}-{s.day}-{kind}", 0) >= e.max_entries:
            return False, f"이번 {name} 진입 {e.max_entries}번 다 씀"
        return True, ""

    def _paper_inverse_signal(self, now):
        """KODEX 200을 코스피200 대용으로 사용. 완성된 5분봉과 현재가가 함께 저점을 이탈해야 함."""
        if self.broker.real or not self.cfg.codex.primary:
            return False
        session = self.clock.open_now("KR", now)
        end = now.replace(minute=now.minute // 5 * 5, second=0, microsecond=0)
        start = end - timedelta(minutes=15)
        if not session or start < session.open:
            return False
        try:
            bars = [c for c in self.m.minutes("069500", 22) if start <= c.ts < end]
            if len(bars) != 15 or any(c.ts != start + timedelta(minutes=i) for i, c in enumerate(bars)):
                return False
            pivot = min(c.low for c in bars[5:10])
            return (max(c.high for c in bars[5:10]) < max(c.high for c in bars[:5])
                    and 0 < bars[-1].close < pivot and 0 < self.m.last_price("069500") < pivot)
        except (OSError, ValueError, KeyError, RuntimeError):
            return False

    def entry_window(self, market: str, now: datetime = None, symbol: str = None) -> tuple:
        """장 시간 + 보강 규칙 (연속 손절 쿨다운 · 하루 매수 횟수 · 장 분위기 · 경제지표 발표 시간)."""
        now = now or now_kst()
        ok, why = self._session_window(market, now)
        if not ok:
            return ok, why
        g, sl = self.cfg.guard, self.sleeve(market)
        cd = parse_stamp(sl.cooldown_until)
        if cd and now < cd:
            return False, f"연속 손절 {sl.loss_streak}번 → {cd:%H:%M}까지 쉼 (그 뒤 다시 진입)"
        if sl.entries_today >= g.max_entries_per_day:
            return False, f"오늘 매수 {sl.entries_today}번 (하루 최대 {g.max_entries_per_day}번)"
        level, txt = self.regime(market, now)
        inverse = market == "KR" and symbol in (None, "114800") and level in ("weak", "bad") and self._paper_inverse_signal(now)
        if symbol == "114800" and not inverse:
            return False, "114800 모의 하락 신호 없음"
        if level == "bad" and not inverse:
            return False, f"장 분위기 나쁨 ({txt}) → 신규 매수 중단"
        ev = self.event_now(market, now)
        if ev:
            return False, ev
        return True, ""

    def regime(self, market: str, now: datetime = None) -> tuple:
        """장 분위기: ("ok"|"weak"|"bad", 설명). 지수 등락으로 판단, 2분 캐시."""
        now = now or now_kst()
        g = self.cfg.guard
        if not g.regime:
            return "ok", ""
        cache = self.__dict__.setdefault("_regime", {})
        hit = cache.get(market)
        if hit and now - hit[0] < timedelta(minutes=2):
            return hit[1]
        rows = []                               # (이름, 오늘 등락, 평소 하루 변동폭 or None, 장중 되돌림 비율 or None)
        names = ("KOSPI", "KOSDAQ") if market == "KR" else g.us_index
        for ix in names:
            try:
                if market == "KR":
                    chg = float(self.m.index_change(ix))
                    closes = self.m.index_closes(ix, 21) if hasattr(self.m, "index_closes") else []
                    hist = closes[:-1] if chg else closes
                    rebound = None
                else:
                    p, pc = self.m.last_price(ix), self.m.prev_close(ix)
                    if not (p and pc):
                        continue
                    chg = p / pc - 1
                    hist = [c.close for c in self.m.daily(ix, 22) if c.ts.date().isoformat() < local_today(market)]
                    rebound = None
                    s = self.clock.open_now(market, now)
                    if s and chg < 0:
                        bars = [c for c in self.m.minutes(ix, 400) if c.ts >= s.open]
                        lo = min((c.low for c in bars), default=0)
                        if lo and pc > lo:
                            rebound = (p - lo) / (pc - lo)
                moves = [abs(b / a - 1) for a, b in zip(hist, hist[1:]) if a]
                avg = sum(moves[-20:]) / len(moves[-20:]) if len(moves) >= 5 else None
                rows.append((ix, chg, avg, rebound))
            except Exception:
                continue
        level, parts = 0, []
        for ix, chg, avg, rebound in rows:
            if avg:
                z = -chg / avg
                lv = 2 if z >= g.bad_sigma else 1 if z >= g.weak_sigma else 0
                part = f"{ix} {chg:+.1%} (평소 하루 ±{avg:.1%}의 {max(z, 0):.1f}배)"
            else:
                lv = 2 if chg <= g.bad_index else 1 if chg <= g.weak_index else 0
                part = f"{ix} {chg:+.1%}"
            if lv and rebound is not None and rebound >= g.rebound_ratio:
                lv -= 1
                part += f" · 저점에서 {rebound:.0%} 되돌림"
            level = max(level, lv)
            parts.append(part)
        res = (("ok", "weak", "bad")[level], " · ".join(parts))
        cache[market] = (now, res)
        return res

    def event_now(self, market: str, now: datetime = None) -> str:
        """브리핑에서 받은 경제지표·금리 발표 시각 전후면 이유 문구."""
        now = now or now_kst()
        block = timedelta(minutes=self.cfg.guard.event_block_min)
        for ev in (self.state.brief.get(market) or {}).get("events") or []:
            t = parse_stamp(str(ev.get("time", ""))[:16].replace(" ", "T")) if isinstance(ev, dict) else None
            if t and abs(now - t) <= block:
                return f"{ev.get('name', '발표')} ({t:%H:%M}) 전후 {self.cfg.guard.event_block_min}분 신규 매수 금지"
        return ""

    def _session_window(self, market: str, now: datetime = None) -> tuple:
        now = now or now_kst()
        s = self.clock.open_now(market, now)
        if not s:
            ext = self.ext_now(market, now)
            if ext and not self.cfg.sleeve(market).net_target:
                return self._ext_entry_window(market, ext[0], ext[1], now)
            return False, f"{MK_NAME[market]} 장 시간이 아님"
        if market == "KR":
            t = self.cfg.kr_time
            start = max(_hm(t.first_entry, s.open), s.open + timedelta(minutes=15))
            end = min(_hm(t.last_entry, s.open), s.close - timedelta(minutes=60))
        else:
            uf = self.cfg.us_filter
            start = s.open + timedelta(minutes=uf.no_entry_first_min)
            end = s.close - timedelta(minutes=uf.last_entry_before_close_min)
        if now < start:
            return False, f"진입은 {start:%H:%M}부터 (개장 직후 출렁임 회피)"
        if now > end:
            return False, f"{end:%H:%M} 이후 신규 진입 금지 (마감 전 정리 시간)"
        return True, ""

    # ================================================================ 종목 숫자 (위험 검사·도구용)
    def quote_facts(self, symbol: str) -> Quote:
        mk = market_of(symbol)
        price = float(self.m.last_price(symbol))
        q = Quote(price=price)
        try:
            q.prev_close = float(self.m.prev_close(symbol)) if hasattr(self.m, "prev_close") else 0.0
        except Exception:
            pass
        try:
            d = self.m.daily(symbol, 12) if hasattr(self.m, "daily") else []
            past = [c for c in d if c.ts.date().isoformat() < local_today(mk)][-10:]
            if len(past) >= 5:
                q.atr_pct = sum((c.high - c.low) / c.close for c in past if c.close) / len(past)
            if past:
                q.prev_high = past[-1].high
            if d and d[-1].ts.date().isoformat() >= local_today(mk):
                q.day_high = d[-1].high
            ext0 = None if self.clock.open_now(mk) else self.ext_now(mk)
            if d and ext0 and ext0[0] == "day":                          # 데이마켓: 전날 정규장 거래대금 (밤에 팔 수 있나)
                q.dollar_volume = d[-1].volume * d[-1].close
            elif d and d[-1].ts.date().isoformat() >= local_today(mk):   # 오늘 봉이 있을 때만
                q.dollar_volume = d[-1].volume * price
            else:                                                       # 없으면 오늘 1분봉 합계
                s = self.clock.open_now(mk)
                ext = None if s else self.ext_now(mk)
                start = s.open if s else (ext[1].pre_open if ext and ext[0] == "pre" else
                                          ext[1].close if ext else None)
                if start:
                    n = int((now_kst() - start).total_seconds() / 60) + 2
                    bars = [c for c in self.m.minutes(symbol, min(400, n)) if c.ts >= start]
                    q.dollar_volume = sum(c.close * c.volume for c in bars)
        except Exception:
            pass
        try:
            info = self.m.stock_info([symbol]).get(symbol, {}) if hasattr(self.m, "stock_info") else {}
            if info.get("shares"):
                q.market_cap = info["shares"] * price
            q.leverage = float(info["leverage"]) if info.get("leverage") else None
            q.suspended = bool(info.get("suspended") or info.get("liquidation"))
        except Exception:
            pass
        try:
            ob = self.m.orderbook(symbol) if hasattr(self.m, "orderbook") else {}
            q.spread_pct = ob.get("spread_pct")
            bv, av = sum(v for _, v in ob.get("bids") or []), sum(v for _, v in ob.get("asks") or [])
            q.book_ratio = round(bv / av, 2) if av else None
        except Exception:
            pass
        try:
            bars = self.m.minutes(symbol, 60)
            if mk == "US" and self.cfg.us.net_target:
                now = now_kst()
                session = self.clock.open_now(mk, now)
                cutoff = now.replace(second=0, microsecond=0)
                done = [b for b in bars if session and session.open <= b.ts < cutoff][-23:]
                if len(done) >= 13 and all(b.ts == cutoff - timedelta(minutes=len(done)-i)
                                          for i, b in enumerate(done)):
                    base = sum(b.volume for b in done[:-3]) / (len(done) - 3)
                    q.volume_ratio_3m = sum(b.volume for b in done[-3:]) / (3 * base) if base else None
                    q.turnover_3m = sum(b.value for b in done[-3:])
            groups = [bars[i:i + 5] for i in range(0, len(bars) - 4, 5)]
            rng = [(max(c.high for c in g) - min(c.low for c in g)) / g[-1].close for g in groups if g[-1].close]
            if len(rng) >= 4:
                q.atr5_pct = sum(rng) / len(rng)
        except Exception:
            pass
        try:
            s = self.clock.open_now(mk)
            if s and self.cfg.guard.vwap_check:
                n = int(s.minutes_since_open(now_kst())) + 2
                bars = [c for c in self.m.minutes(symbol, min(400, n)) if c.ts >= s.open]
                vv = sum(c.volume for c in bars)
                q.vwap = sum(c.close * c.volume for c in bars) / vv if vv else None
        except Exception:
            pass
        if mk == "KR" and hasattr(self.m, "warnings"):
            try:
                q.warnings = self.m.warnings(symbol)
            except Exception:
                pass
        return q

    def quotes(self, symbols: List[str]) -> List[dict]:
        prices = self.m.last_prices(symbols)
        names = self.m.names(symbols) if hasattr(self.m, "names") else {}
        out = []
        for s in symbols:
            p = prices.get(s)
            row = {"symbol": s, "name": names.get(s, ""), "price": p}
            try:
                pc = self.m.prev_close(s)
                row["prev_close"], row["change"] = pc, round(p / pc - 1, 4) if pc and p else None
                d = self.m.daily(s, 2)
                if d and p:
                    row["value_today"] = round(d[-1].volume * p)
            except Exception:
                pass
            out.append(row)
        return out

    def plan_buy(self, req: dict, now: datetime = None) -> BuyPlan:
        sym = str(req.get("symbol", "")).strip()
        mk = market_of(sym)
        sym = sym.upper() if mk == "US" else sym
        req = dict(req, symbol=sym)
        scfg = self.cfg.sleeve(mk)
        sleeve = self.sleeve(mk)
        try:
            if mk == "US" and not us_single_stock(sym, self.m.stock_info([sym]).get(sym, {})):
                return BuyPlan(False, "미국 개별주 유형 미확인 또는 ETF·ETN", symbol=sym, market=mk)
            if scfg.net_target:
                self._account_base()
            q = self.quote_facts(sym)
            prices = self.prices(mk)
            budget, cash = self.budget(mk, prices)
        except Exception as e:
            return BuyPlan(False, f"시세/잔고 조회 실패: {e}", symbol=sym, market=mk)
        if getattr(self.broker, "pending", {}):
            return BuyPlan(False, "미확정 주문 대조 필요", symbol=sym, market=mk)
        if sym == "114800" and self.broker.real:
            return BuyPlan(False, "114800은 모의검증 전용", symbol=sym, market=mk)
        if scfg.net_target:
            if not self.clock.open_now(mk, now):
                return BuyPlan(False, "순익 단타는 정규장만 진입", symbol=sym, market=mk)
            if q.spread_pct is None or not 0 <= q.spread_pct <= 0.004 or not q.dollar_volume or q.dollar_volume < scfg.min_amount:
                return BuyPlan(False, "당일 거래대금 또는 호가 유동성 부족", symbol=sym, market=mk)
            if (q.volume_ratio_3m or 0) < self.cfg.scanner(mk).plan_vol_mult:
                return BuyPlan(False, "최근 완성 3분봉의 거래량 증가 미확인", symbol=sym, market=mk)
            if req.get("_trigger") and q.price < req["_trigger"]:
                return BuyPlan(False, "계획 돌파 가격 이탈", symbol=sym, market=mk)
        if q.atr_pct is not None and q.atr_pct < scfg.min_atr_pct and abs(q.change or 0) < scfg.issue_move_pct:
            return BuyPlan(False, f"변동성이 너무 낮음 (최근 하루 평균 진폭 {q.atr_pct:.1%} < {scfg.min_atr_pct:.1%}, "
                                  f"오늘 {(q.change or 0):+.1%}) — 단타에 안 맞음. 오늘 ±{scfg.issue_move_pct:.0%} 넘게 "
                                  f"움직이는 큰 이슈가 있을 때만", symbol=sym, market=mk)
        uf = self.cfg.us_filter
        ext = None if self.clock.open_now(mk, now) else self.ext_now(mk, now)
        if ext:                           # 정규장 밖: 무조건 '아주 위험' 크기, 미장은 프리마켓 기준 거래대금·호가
            e = self.cfg.ext
            req = dict(req, risk="very_high")
            if ext[0] == "day":
                uf = dataclasses.replace(uf, max_spread_pct=e.day_max_spread_pct)
            else:
                uf = dataclasses.replace(uf, min_dollar_volume=e.us_min_dollar_volume,
                                         max_spread_pct=e.us_max_spread_pct)
        level, rtxt = self.regime(mk, now)
        extra = []
        if norm_tier(req.get("risk")) == "a_grade":       # A급(1회 손실 1.5%)은 조건이 다 맞을 때만
            ok_a, why_a = self._a_grade_ok(mk, sym, req, level, now)
            if not ok_a:
                req = dict(req, risk="normal")
                extra.append(f"A급 조건 미달 → 보통 ({why_a})")
        if level == "weak":                    # 장 분위기 약함 → 한 단계 위험하게 보고 수량 절반
            req = dict(req, risk=max_tier(req.get("risk"), "high"))
        if q.market_cap and q.market_cap < scfg.small_cap and (q.change or 0) >= 0.05:
            req = dict(req, risk=max_tier(req.get("risk"), "high"))      # 중소형 급등주 → 최소 '위험'(소액)
            extra.append("중소형 급등주 → 최소 '위험' 등급 (소액)")
        if q.atr5_pct:                         # 변동성 큰 종목: 손절폭 상한을 넓힘 (수량이 줄어 잃는 돈은 같음)
            cap = min(scfg.vol_max_stop_pct, max(scfg.max_stop_pct, q.atr5_pct * scfg.vol_stop_mult))
            if cap > scfg.max_stop_pct:
                scfg = dataclasses.replace(scfg, max_stop_pct=cap)
                extra.append(f"5분봉 진폭 {q.atr5_pct:.1%} → 손절폭 상한 {cap:.1%} (수량 줄여 손실 금액은 동일)")
        if scfg.net_target and self.broker.real:
            try:
                fee = self.broker.fee_rates()[mk]
                if not 0 <= fee < 1:
                    raise ValueError("잘못된 요율")
            except (KeyError, ValueError, TypeError, OSError, RuntimeError):
                return BuyPlan(False, "미장 계좌 수수료율 확인 대기", symbol=sym, market=mk)
        else:
            fee = self.fee(mk)
        plan = plan_buy(req, q, sleeve, scfg, uf, budget, cash, prices, fee, self.entry_window(mk, now, sym))
        if plan.ok:
            if scfg.net_target and q.turnover_3m < 50 * plan.notional:
                return BuyPlan(False, "최근 3분 거래대금이 주문금액의 50배 미만", symbol=sym, market=mk)
            why = self._entry_check(mk, q, plan)
            if why:
                return BuyPlan(False, why, symbol=sym, market=mk)
            if level == "weak":
                plan.notes.append(f"장 분위기 약함 ({rtxt}) → 수량 절반")
            plan.notes += extra
            if q.book_ratio is not None:
                plan.notes.append(f"호가 잔량 매수/매도 {q.book_ratio:.2f}배")
        if ext and plan.ok:
            plan.notes = [n for n in plan.notes if not n.startswith("위험 등급")] + \
                [f"{EXT_NAME[ext[0]]} 매수 → '아주 위험' 크기로 소액, 동시에 1종목"]
        return plan

    def _a_grade_ok(self, mk: str, sym: str, req: dict, level: str, now: datetime) -> tuple:
        """A급 = 분봉 신호/조건부 계획 돌파 + Codex 승인 + 장 분위기 정상 + 정규장 + (국장) 외인·기관 매수."""
        if req.get("_source") not in ("분봉신호", "조건부계획"):
            return False, "분봉 신호나 조건부 계획 돌파가 아님"
        reviewer = "Claude" if self.cfg.codex.primary else "Codex"
        if f"{reviewer} 승인" not in str(req.get("reason", "")):
            return False, f"{reviewer} 승인 없음"
        if level != "ok":
            return False, "장 분위기가 정상이 아님"
        if not self.clock.open_now(mk, now):
            return False, "정규장이 아님"
        if mk == "KR":
            d = (self.__dict__.get("_kr_cache", {}).get(sym) or (None, {}))[1] or self._kr_detail(sym)
            if not ((d.get("외인_최근일_억") or 0) > 0 or (d.get("기관_최근일_억") or 0) > 0):
                return False, "외인·기관 순매수 아님"
        return True, ""

    def _entry_check(self, mk: str, q: Quote, plan: BuyPlan) -> str:
        """진입 확인: VWAP 아래(약세)거나 1차 익절가 바로 앞에 저항(당일·전일 고점)이 있으면 거절 이유."""
        g = self.cfg.guard
        if g.vwap_check and q.vwap and plan.limit < q.vwap * (1 - g.vwap_tol):
            return f"VWAP {fmt(mk, q.vwap)} 보다 아래 (약세) → 단타 진입 안 함"
        room = (plan.tp1 or 0) - plan.limit
        for lv, name in ((q.day_high, "당일 고점"), (q.prev_high, "전일 고점")):
            # 고점 바로 밑(0.3% 이내)은 '돌파 시도' 자리라 허용, 그보다 위에서 막고 있으면 거절
            if lv and room > 0 and plan.limit * 1.003 < lv < plan.tp1 and (lv - plan.limit) < g.resistance_ratio * room:
                return (f"바로 위 저항 {name} {fmt(mk, lv)} (지정가 대비 {lv / plan.limit - 1:+.1%}) — "
                        f"1차 익절 {fmt(mk, plan.tp1)} 전에 막힐 수 있음. 돌파 확인 후 진입")
        return ""

    # ================================================================ Claude 에게 주는 정보
    def rules_text(self, market: str) -> str:
        s = self.cfg.sleeve(market)
        if s.net_target:
            return (f"미국 정규장 단타. 수수료 포함 매수 원가 대비 예상 매도비용 차감 후 +{s.net_target:.1%} 전량 지정가 익절. "
                    f"종목 수는 현금·비중·합산 위험 예산으로 정한다. 마감에는 호재 근거와 출처가 확인된 종목의 익일 보유를 심사한다. 좁은 호가와 충분한 거래대금, 가까운 손절 자리가 "
                    "있는 개별주만 검증하라. 종목별 직전 분봉 저점·변동성과 무효화 가격을 근거로 stop을 제안하라. 미리 검증한 조건부 돌파 계획을 우선하라.")
        mode = ("[초단타 모드] 변동성 큰 종목 여러 개를 소액씩 5~30분 짧게: 1R 에서 절반 익절·2차 익절 2R, 1차 익절 뒤 손절가는 "
                "최근 3분 저점 따라 바짝. 지금 터지는 종목을 넓게 보고 조건부 계획(plans)을 최대 8개까지 적극적으로 걸어라. "
                "한 번에 여러 종목 동시 보유 가능 (전체 손절 위험 합계로 제한). ") if self.cfg.strategy == "scalp" else ""
        t = mode + (f"손절폭 {s.min_stop_pct:.1%}~{s.max_stop_pct:.1%} (벗어나면 조정), 1차 익절 최소 +{s.min_tp1_pct:.1%}, "
             f"2차 익절 ≥ 손절폭×{s.min_reward_r:g}, 지정가는 현재가 +{s.max_chase_pct:.1%} 이내, 동시 보유 {s.max_positions}종목, "
             f"오늘 손절한 종목 재진입 금지, 손절가는 올리기만 가능, "
             f"최근 하루 평균 진폭 {s.min_atr_pct:.1%} 미만인 저변동 종목(SPY·QQQ·대형 우량주)은 오늘 ±{s.issue_move_pct:.0%} "
             f"넘게 움직이지 않으면 거절")
        if market == "US":
            u = self.cfg.us_filter
            t += (f"; 미장: ${u.min_price:g} 미만·오늘 거래대금 ${u.min_dollar_volume / 1e6:.0f}M 미만·호가차이 {u.max_spread_pct:.0%} 초과 거절, "
                  f"시총 $300M 미만·+40% 급등·호가차이 0.4% 초과는 '아주 위험'(소액, 동시 1종목), "
                  f"개장 후 {u.no_entry_first_min}분·마감 {u.last_entry_before_close_min}분 전부터 진입 금지")
        else:
            t += "; 국장: 투자경고/위험/과열 종목 거절, 당일 +15% 넘은 종목은 '아주 위험'"
        ext = self.ext_now(market)
        if ext:
            e = self.cfg.ext
            t += (f"; 지금은 {EXT_NAME[ext[0]]}: 무조건 '아주 위험' 크기(1회 손실 1/4), 동시에 {e.max_positions}종목, "
                  f"지정가만" + (f", 프리마켓 거래대금 ${e.us_min_dollar_volume / 1e6:.0f}M 미만·호가차이 "
                                 f"{e.us_max_spread_pct:.1%} 초과 거절, 산 종목은 정규장까지 이어서 관리"
                                 if ext[0] == "pre" else
                                 f", 데이마켓 호가차이 {e.day_max_spread_pct:.1%} 초과·전날 정규장 거래대금 $5M 미만 거절, "
                                 f"오늘 밤 프리장·정규장에 오를 종목만, 산 종목은 밤까지 이어서 관리"
                                 if ext[0] == "day" else
                                 ", 서버 자동손절이 정규장에서만 돼서 봇이 직접 감시해 지정가로 매도, 19:45 전량 정리"))
        return t

    def _pos_view(self, p: Position, price: float) -> dict:
        return {"symbol": p.code, "name": p.name, "qty": p.qty, "entry": p.entry, "price": price,
                "pnl_pct": round(price / p.entry - 1, 4) if price and p.entry else None,
                "stop": p.stop, "tp1": p.tp1, "tp1_done": p.tp1_done, "tp2": p.tp2, "risk": p.risk,
                "mode": p.mode, "carry_until_day": p.carry_until_day, "carry_reason": p.carry_reason, "opened": p.opened, "auto_exit": p.guard}

    def account_view(self, markets=None) -> dict:
        out = {}
        now = now_kst()
        for mk in markets or self.cfg.markets:
            sl, scfg = self.sleeve(mk), self.cfg.sleeve(mk)
            prices = self.prices(mk)
            try:
                budget, cash = self.budget(mk, prices)
            except Exception as e:
                out[mk] = {"error": f"잔고 조회 실패: {e}"}
                continue
            s = self.clock.session(mk, now)
            ok, why = self.entry_window(mk, now)
            day = sl.day_pct(prices)
            out[mk] = {
                "currency": "KRW" if mk == "KR" else "USD",
                "session": {"open": f"{s.open:%m-%d %H:%M}", "close": f"{s.close:%m-%d %H:%M}",
                            "is_open": s.is_open(now)} if s else "오늘 휴장",
                "budget": round(budget, 2), "cash": round(cash, 2),
                "today": {"pnl": round(sl.day_pnl(prices), 2), "pct": round(day, 4),
                          "target": scfg.daily_target, "target_hit": sl.target_hit,
                          "loss_limit": -scfg.daily_loss_limit, "entries": sl.entries_today,
                          "stopped_symbols": sl.stopped_today},
                "can_buy": (ok and not sl.halted and scfg.has_slot(sl.active_count())),
                "why_not": sl.halted or why or ("보유 종목 수 꽉 참" if not scfg.has_slot(sl.active_count()) else ""),
                "total_assets_usd": sl.account_base_usd if mk == "US" else None,
                "daily_goal_usd": sl.account_base_usd * scfg.daily_target if mk == "US" else None,
                "risk_per_trade": {t: round(budget * scfg.risk_per_trade * v[0], 2) for t, v in scfg.tiers.items()},
                "positions": [self._pos_view(p, prices.get(c, 0)) for c, p in sl.positions.items()],
            }
        return out

    def market_overview(self, market: str) -> dict:
        out = {"fx_usdkrw": self.fx() or None}
        s = self.clock.session(market)
        out["session"] = {"open": f"{s.open:%m-%d %H:%M}", "close": f"{s.close:%m-%d %H:%M}"} if s else "휴장"
        if market == "KR":
            for idx in ("KOSPI", "KOSDAQ"):
                try:
                    out[idx] = {"change": round(self.m.index_change(idx), 4)}
                    if hasattr(self.m, "market_flows"):
                        f = self.m.market_flows(idx)
                        out[idx]["net_buy_krw_억"] = {k: round(f.get(k, 0) / 1e8) for k in ("foreign", "institution", "individual")}
                except Exception as e:
                    out[idx] = f"조회 실패: {e}"
        else:
            try:
                out["etf"] = {r["symbol"]: r.get("change") for r in self.quotes(["SPY", "QQQ", "IWM", "DIA"])}
            except Exception as e:
                out["etf"] = f"조회 실패: {e}"
        return out

    def candidates(self, market: str) -> List[dict]:
        """랭킹에서 후보 모으기 (판단 재료일 뿐, 고르는 건 Claude)."""
        rows: Dict[str, dict] = {}

        def add(r, tag):
            x = rows.setdefault(r["symbol"], {"symbol": r["symbol"], "price": r.get("price"),
                                              "change": r.get("change"), "amount": r.get("amount"), "tags": []})
            x["tags"].append(tag)
            if x.get("change") is None and r.get("change") is not None:
                x["change"] = r["change"]
        try:
            turnover = self.m.rankings(market, "MARKET_TRADING_AMOUNT", "realtime", 20, True)
            for index, r in enumerate(turnover, 1):
                add(r, "거래대금상위")
                if market == "KR":
                    rows[r["symbol"]]["거래대금순위"] = int(r.get("rank") or index)
            for r in self.m.rankings(market, "TOP_GAINERS", "1d", 15, True):
                add(r, "상승률상위")
            try:
                for r in self.m.rankings(market, "MARKET_TRADING_VOLUME", "realtime", 15, True):
                    add(r, "거래량상위")
            except Exception:
                pass
        except Exception as e:
            return [{"error": f"랭킹 조회 실패: {e}"}]
        if market == "KR" and hasattr(self.m, "flow_rankings"):
            try:
                fr = self.m.flow_rankings(10)
                for who, tag in (("foreigner", "외인순매수"), ("institution", "기관순매수")):
                    for sym, amt in fr.get(who, {}).get("buy", [])[:10]:
                        x = rows.setdefault(sym, {"symbol": sym, "price": None, "change": None, "amount": None, "tags": []})
                        x["tags"].append(f"{tag}{amt / 1e8:.0f}억")
                    for sym, amt in fr.get(who, {}).get("sell", [])[:10]:
                        if sym in rows:
                            rows[sym]["tags"].append(f"{tag.replace('순매수', '순매도')}{amt / 1e8:.0f}억")
            except Exception:
                pass
        syms = list(rows)
        try:
            info = self.m.stock_info(syms) if hasattr(self.m, "stock_info") else {}
        except Exception:
            info = {}
        if market == "US":
            rows = {s: x for s, x in rows.items() if us_single_stock(s, info.get(s, {}))}
        for s, x in rows.items():
            i = info.get(s, {})
            x["name"] = i.get("name", "")
            if i.get("shares") and x.get("price"):
                x["_mcap"] = i["shares"] * x["price"]
                if market == "US":
                    x["mcap_musd"] = round(x["_mcap"] / 1e6)
                else:
                    x["시총_억"] = round(x["_mcap"] / 1e8)
            if i.get("type") in ("ETF", "FOREIGN_ETF", "ETN"):
                x["tags"].append(i["type"])
        self.seen[market].update(syms)
        scfg = self.cfg.sleeve(market)
        rows = {s: x for s, x in rows.items() if x.get("amount") is None or x["amount"] >= scfg.min_amount}
        for x in rows.values():
            x["score"] = self._momentum_score(x, scfg)
        def priority(row):
            rank = row.get("거래대금순위")
            # Keep the five turnover leaders visible even when other ranking feeds overlap.
            tier = 0 if rank and rank <= 5 else 1 if rank else 2
            return tier, -row["score"], -(row.get("amount") or 0)

        out = sorted(rows.values(), key=priority)[:30]
        if market == "KR":
            for x in out[:20]:
                x.update(self._kr_detail(x["symbol"], x.get("price")))
                vr = x.get("거래량_20일평균대비")
                if vr:
                    x["score"] = round(x["score"] + min(vr, 6.0) - 1, 1)
            out.sort(key=priority)
        for x in out:
            x.pop("_mcap", None)
        if market == "KR":
            out = [row for row in out if row["symbol"] != "114800"]
            if self.regime(market)[0] in ("weak", "bad") and self._paper_inverse_signal(now_kst()):
                out.insert(0, {"symbol": "114800", "name": "KODEX 인버스", "tags": ["모의 전용 · 코스피200 저점 이탈"]})
        if market == "US" and self.cfg.us.net_target and hasattr(self.m, "session_minutes"):
            try:
                from .us_replay import record_candidates
                now = now_kst()
                session = self.clock.open_now("US", now)
                if session:
                    record_candidates(self.home, session, now, [r["symbol"] for r in out[:self.cfg.scan.top]])
            except Exception as err:
                print(f"(백테스트 후보 기록 실패: {type(err).__name__})", flush=True)
        return out

    @staticmethod
    def _momentum_score(x: dict, scfg) -> float:
        """'지금 터지는 종목' 점수: 등락률 구간 · 순위 태그 · 대형주 감점 (단타 후보 순서)."""
        chg = x.get("change") or 0.0
        s = 0.0
        if 0.03 <= chg <= 0.25:
            s += 3
        elif chg > 0.25:
            s += 1
        elif chg < 0:
            s -= 2
        for t in x.get("tags", []):
            s += 2 if t in ("거래량상위", "상승률상위") else 1 if t == "거래대금상위" or "순매수" in t else \
                -2 if t in ("ETF", "FOREIGN_ETF", "ETN") else -1 if "순매도" in t else 0
        if (x.get("_mcap") or 0) >= scfg.big_cap and abs(chg) < 0.03:
            s -= 4
        return s

    def _kr_detail(self, sym: str, price: float = None) -> dict:
        """국장 후보 숫자: 거래대금·거래량 배수(20일 평균 대비)·외인/기관 순매수(오늘·5일, 억 원). 5분 캐시."""
        now = now_kst()
        cache = self.__dict__.setdefault("_kr_cache", {})
        hit = cache.get(sym)
        if hit and now - hit[0] < timedelta(minutes=5):
            return hit[1]
        out = {}
        try:
            d = self.m.daily(sym, 21)
            if d:
                today, past = d[-1], d[:-1][-20:]
                price = price or today.close
                out["거래대금_억"] = round(today.volume * today.close / 1e8, 1)
                avg = sum(c.volume for c in past) / len(past) if past else 0
                if avg:
                    out["거래량_20일평균대비"] = round(today.volume / avg, 1)
        except Exception:
            pass
        try:
            f = self.m.flows(sym, 5) if hasattr(self.m, "flows") else []
            if f and price:
                eok = lambda v: round((v or 0) * price / 1e8, 1)
                out["외인_최근일_억"], out["기관_최근일_억"] = eok(f[0].get("foreign")), eok(f[0].get("institution"))
                out["외인_5일_억"] = eok(sum(r.get("foreign") or 0 for r in f))
                out["기관_5일_억"] = eok(sum(r.get("institution") or 0 for r in f))
                out["수급_기준일"] = f[0].get("date")
        except Exception:
            pass
        cache[sym] = (now, out)
        return out

    def snapshot(self, market: str, candidates=None) -> dict:
        snap = {"account": self.account_view([market]).get(market), "market": self.market_overview(market),
                "candidates": self.candidates(market) if candidates is None else candidates}
        if self.journal.recent[market]:
            snap["recent_trade_reviews"] = list(self.journal.recent[market])
        b = self.state.brief.get(market)
        s = self.clock.session(market)
        if b and s and b.get("day") == s.day:
            snap["today_plan"] = {"plan": b.get("plan"), "watch": b.get("watch"), "avoid": b.get("avoid")}
        lc = self.state.last_cycle.get(market)
        if lc:
            snap["last_cycle"] = lc
        live = [{k: v for k, v in p.items() if k in ("symbol", "trigger", "limit", "stop", "reason")}
                | {"until": p["expires"].strftime("%H:%M")} for p in (self.plans.get(market) or {}).values()]
        if live:
            snap["active_plans"] = live          # 지금 걸려 있는 조건부 계획 (새 판단의 plans 로 통째로 바뀜)
        return snap

    # ================================================================ Claude 호출 (백그라운드)
    def _busy(self) -> bool:
        return self._job_result is not None or (self._job is not None and self._job.is_alive())

    def _launch(self, kind: str, market: str, fn) -> None:
        def work():
            try:
                self._job_result = (kind, market, fn(), None)
            except Exception as e:
                self._job_result = (kind, market, None, e)
        self._job_result = None
        self._job_started = _time.monotonic()
        if self.async_agent:
            self._job = threading.Thread(target=work, daemon=True)
            self._job.start()
        else:
            work()
            self._collect_job()

    def _collect_job(self) -> None:
        if (self._job and self._job.is_alive()) or self._job_result is None:
            return
        kind, market, res, err = self._job_result
        self._job_result, self._job = None, None
        if self.cfg.codex.primary and kind in ("scan", "quick", "cycle", "closing") and _time.monotonic() - self._job_started > 75:
            self.notify.send("판단 시세가 75초 이상 경과하여 폐기", push=False)
            return
        if err:
            self.notify.send(f"⚠️ AI {kind} 처리 오류: {err}")
            return
        if kind == "scan":
            sigs, ext = res
            if sigs:
                self._dispatch_signals(market, now_kst(), ext, sigs)
            return
        if kind == "brief":
            self._apply_brief(market, res)
        else:
            self.apply_cycle(market, res, closing=(kind == "closing"), quick=(kind == "quick"))

    def start_brief(self, market: str, s: Session) -> None:
        def brief():
            snap = {"account": self.account_view([market]).get(market), "market": self.market_overview(market),
                    "candidates": self.candidates(market)}
            return self.agent.brief(market, snap, f"{s.open:%H:%M}")
        self.notify.send(f"🧠 {MK_NAME[market]} 장전 브리핑 요청 · 개장 {s.open:%H:%M}", push=False)
        self._launch("brief", market, brief)

    def _apply_brief(self, market: str, res) -> None:
        s = self.clock.session(market)
        self.log_opinions(market, "장전 브리핑", res)
        if not res or not res.ok:
            self.notify.send(f"⚠️ {MK_NAME[market]} 브리핑 실패: {res.error if res else '?'} (장중 판단은 그대로 진행)")
            return
        d = res.data
        self.state.brief[market] = {"day": s.day if s else "", "plan": d.get("plan"), "watch": d.get("watch", [])[:10],
                                    "avoid": d.get("avoid", [])[:10], "model": res.model,
                                    "events": [e for e in d.get("events") or [] if isinstance(e, dict)][:10]}
        self._save()
        watch = ", ".join(f"{w.get('name') or ''}({w.get('symbol')})" for w in d.get("watch", [])[:10] if isinstance(w, dict))
        self.notify.send(f"📋 [{MK_NAME[market]} 오늘 계획 준비 완료] 장중 판단 때 이 계획을 참고합니다",
                         telegram=f"📋 [{MK_NAME[market]} 오늘 계획 · {res.model}]\n{d.get('plan', '')}\n관심: {watch or '-'}")

    # ================================================================ 조건부 매수 계획 (AI 가 미리 계획 → 봇이 순간에 매수)
    def register_plans(self, market: str, plans: List[dict], replace: bool = True) -> List[str]:
        now, sc = now_kst(), self.cfg.scanner(market)
        book = self.plans.setdefault(market, {})
        if replace:
            book.clear()
        sl = self.sleeve(market)
        out = []
        names = self.names([str(p.get("symbol", "")).strip().upper() if market == "US" else str(p.get("symbol", "")).strip()
                            for p in plans if isinstance(p, dict)])
        for p in plans[:sc.plan_max]:
            if not isinstance(p, dict):
                continue
            sym = str(p.get("symbol", "")).strip()
            sym = sym.upper() if market == "US" else sym
            trig, stop = _num(p.get("trigger")), _num(p.get("stop"))
            if not sym or market_of(sym) != market or not trig or not stop or stop >= trig:
                continue
            if sym in sl.positions or sym in sl.stopped_today:
                continue
            limit = _num(p.get("limit")) or trig * 1.003
            if self.cfg.sleeve(market).net_target and trig > limit:
                continue
            if sym not in book and len(book) >= sc.plan_max:
                continue
            max_valid = 5 if self.cfg.sleeve(market).net_target else 60
            valid = max(1, min(max_valid, int(_num(p.get("valid_min")) or 30)))
            book[sym] = {"symbol": sym, "name": names.get(sym, sym), "trigger": trig, "limit": max(limit, trig),
                         "stop": stop, "tp1": p.get("tp1"), "tp2": p.get("tp2"), "risk": p.get("risk", "normal"),
                         "reason": str(p.get("reason", ""))[:200], "expires": now + timedelta(minutes=valid),
                         "next": now, "missed": False}
            out.append(f"조건부 계획 {names.get(sym, sym)}({sym}): {fmt(market, trig)} 거래량 실려 돌파하면 "
                       f"{fmt(market, book[sym]['limit'])} 매수 (손절 {fmt(market, stop)}) · {now + timedelta(minutes=valid):%H:%M}까지")
        return out

    def check_plans(self, market: str, now: datetime = None) -> None:
        """1분봉을 보다가 계획한 가격을 거래량 실려 넘으면 AI 를 다시 부르지 않고 바로 매수."""
        now = now or now_kst()
        book = self.plans.get(market) or {}
        if not book:
            return
        sc = self.cfg.scanner(market)
        for sym, p in list(book.items()):
            if now >= p["expires"]:
                del book[sym]
                continue
            if now < p["next"]:
                continue
            p["next"] = now + timedelta(seconds=3 if self.cfg.sleeve(market).net_target else 20)
            ok, why = self.entry_window(market, now, sym)
            if not ok:
                continue
            try:
                bars = self.m.minutes(sym, 25)
            except Exception:
                continue
            if len(bars) < 10:
                continue
            if self.cfg.sleeve(market).net_target and not timedelta(0) <= now - bars[-1].ts <= timedelta(seconds=90):
                continue
            price = bars[-1].close
            if price < p["trigger"]:
                continue
            base = bars[-23:-3] or bars[:-3]
            avg = sum(c.volume for c in base) / len(base) if base else 0
            vol_x = (sum(c.volume for c in bars[-3:]) / 3) / avg if avg else 0
            if vol_x < sc.plan_vol_mult:
                continue
            if price > p["limit"] * (1 + sc.plan_max_over_limit):
                if not p["missed"]:
                    p["missed"] = True
                    self.notify.send(f"⏭️ [{MK_NAME[market]}] {p['name']}({sym}) 계획가 {fmt(market, p['trigger'])} 돌파했지만 "
                                     f"이미 {fmt(market, price)} 로 너무 올라감 → 추격 안 함 (눌리면 계획 유지)", push=False)
                continue
            limit = min(p["limit"], ceil_px(market, price * 1.003))
            req = {"symbol": sym, "limit": limit, "stop": p["stop"], "tp1": p["tp1"], "tp2": p["tp2"], "risk": p["risk"],
                   "_source": "조건부계획", "_trigger": p["trigger"], "reason": p["reason"]}
            plan = self.plan_buy(req, now)
            tag = f"{p['name']}({sym})"
            if not plan.ok:
                self.notify.send(f"🎯 [{MK_NAME[market]}] {tag} 계획가 돌파 (거래량 {vol_x:.1f}배) → 봇이 거절: {plan.reason}",
                                 push=False)
                del book[sym]
                continue
            with self.lock:
                if now_kst() >= p["expires"]:
                    del book[sym]
                    continue
                plan.trigger, plan.expires = p["trigger"], p["expires"]
                r = self.enter(plan, f"[조건부 계획 돌파 · 거래량 {vol_x:.1f}배] {p['reason']}", "조건부계획")
            entered = sym in self.sleeve(market).positions
            if entered or p.get("last_result") != r:
                self.notify.send(f"🎯 [{MK_NAME[market]} 조건부 매수] {tag} {fmt(market, p['trigger'])} 돌파 · 거래량 {vol_x:.1f}배 → {r}",
                                 push=entered)
                p["last_result"] = r
            if entered:
                del book[sym]

    # ================================================================ 분봉 스캐너 → 바로 판단
    def scan(self, market: str, now: datetime = None) -> List[dict]:
        """후보 상위 종목의 1분봉에서 신호 찾기 (AI 안 씀). [{symbol, name, signal}]"""
        now = now or now_kst()
        sc = self.cfg.scanner(market)
        hit = self._scan_cands.get(market)
        if not hit or now - hit[0] >= timedelta(minutes=5):        # 후보 목록은 5분마다 새로
            cands = [c for c in self.candidates(market) if c.get("symbol") and not c.get("error")]
            hit = (now, cands)
            self._scan_cands[market] = hit
        sl = self.sleeve(market)
        out = []
        for c in hit[1][:sc.top]:
            sym = c["symbol"]
            if sym in sl.positions or sym in sl.stopped_today:
                continue
            seen = self._sig_seen.get(sym)
            if seen and now - seen < timedelta(minutes=sc.symbol_cooldown_min):
                continue
            try:
                bars = self.m.minutes(sym, 30)
                if self.cfg.sleeve(market).net_target and (not bars or not timedelta(0) <= now_kst() - bars[-1].ts <= timedelta(seconds=90)):
                    continue
                sig = scan_bars(bars, sc.vol_mult, sc.max_jump)
            except Exception:
                continue
            if sig:
                signal = {"symbol": sym, "name": c.get("name", ""), "signal": sig, "change": c.get("change")}
                if market == "KR":
                    for key in ("거래대금순위", "amount", "tags", "거래량_20일평균대비", "수급_기준일",
                                "외인_최근일_억", "기관_최근일_억"):
                        if key in c:
                            signal[key] = c[key]
                out.append(signal)
        return out[:3]

    def _try_signals(self, market: str, now: datetime, ext: str = None) -> bool:
        """1분마다 스캔 → 신호가 있으면 그 종목만 빠른 판단 시작. 시작했으면 True."""
        sc = self.cfg.scanner(market)
        if not sc.enabled or now < self._scan_next.get(market, now):
            return False
        self._scan_next[market] = now + timedelta(seconds=sc.every_sec)
        recent = [t for t in self._trig_times.get(market, []) if now - t < timedelta(hours=1)]
        self._trig_times[market] = recent
        if len(recent) >= sc.max_per_hour or (recent and now - recent[-1] < timedelta(minutes=sc.min_gap_min)):
            return False
        if self.async_agent and self.cfg.codex.primary:
            self._launch("scan", market, lambda: (self.scan(market, now), ext))
            return True
        try:
            sigs = self.scan(market, now)
        except Exception as e:
            print(f"(스캔 오류 {market}: {e})", flush=True)
            return False
        if not sigs:
            return False
        self._dispatch_signals(market, now, ext, sigs)
        return True

    def _dispatch_signals(self, market, now, ext, sigs):
        for x in sigs:
            self._sig_seen[x["symbol"]] = now
        self._trig_times[market].append(now)
        self.start_cycle(market, ext=ext, signals=sigs)

    def start_cycle(self, market: str, closing: bool = False, ext: str = None, signals: List[dict] = None) -> None:
        if signals:
            phase = "⚡ 분봉 신호 빠른 판단: " + ", ".join(f"{x.get('name') or x['symbol']} {x['signal']}" for x in signals)
            if ext:
                phase += f" ({EXT_NAME[ext]})"
        else:
            phase = "장 마감 전 판단 (보유 종목을 오늘 팔지, 좋은 종목이면 다음 날로 넘길지)" if closing else \
                f"{EXT_NAME[ext]} 판단 (정규장 밖)" if ext else "장중 판단"
        ok, why = self.entry_window(market)
        if not closing and not ok:
            phase += f" — 신규 매수 불가: {why} (보유 종목 관리만)"
        def analyze():
            self.notify.send(self._cycle_line(market, phase), push=False)
            snap = self.snapshot(market, signals if self.cfg.codex.primary and signals else None)
            if signals:
                snap["signals"] = signals
            return self.agent.cycle(market, phase, snap, self.rules_text(market), closing,
                                    deep=ext, quick=bool(signals))
        self._launch("quick" if signals else "closing" if closing else "cycle", market, analyze)

    def _cycle_line(self, market: str, phase: str) -> str:
        """판단을 요청할 때 한 줄: 누구에게 · 지금 보유·손익 (봇이 살아 있는지도 보임)."""
        who = getattr(self.agent, "label", "AI")
        sl = self.sleeve(market)
        prices = self.prices(market)
        held = []
        for code, p in sl.positions.items():
            now_p = prices.get(code)
            held.append(f"{p.name} {now_p / p.entry - 1:+.1%}" if now_p and p.entry else p.name)
        cur = "KRW" if market == "KR" else "USD"
        line = f"🔎 [{MK_NAME[market]}] {who}에게 판단 요청 — {phase}"
        line += f"\n보유: {', '.join(held) if held else '없음'} · 오늘 손익 {money(cur, sl.day_pnl(prices), True)}"
        if self.plans.get(market):
            line += f" · 조건부 계획 {len(self.plans[market])}개 대기"
        nxt = self.next_cycle.get(market)
        if nxt and "마감" not in phase:
            line += f" · 다음 판단 {nxt:%H:%M}"
        return line

    def log_opinions(self, market: str, kind: str, res) -> None:
        """Claude·Codex 각각의 판단과 사유를 실시간로그.txt 에 (사람이 읽는 글로)."""
        if res is None:
            return
        parts = [r for r in (getattr(res, "parts", None) or [res]) if r is not None]
        try:
            names = self.names(symbols_in(parts))
        except Exception:
            names = {}
        name = lambda sym: names.get(sym, sym)
        for r in parts:
            try:
                self.notify.send(opinion_block(market, kind, r, name), push=False)
            except Exception as e:
                self.notify.send(f"(판단 기록 실패: {e})", push=False)
        notes = getattr(res, "notes", None)
        if notes:
            reviewer = "Claude" if self.cfg.codex.primary else "Codex"
            self.notify.send(f"🤝 [{MK_NAME[market]} {reviewer} 심사 결과] 승인된 매수만 실행\n"
                             + "\n".join("• " + n for n in notes), push=False)

    # ================================================================ Claude 답 실행
    def apply_cycle(self, market: str, res, closing: bool = False, quick: bool = False) -> List[str]:
        results = []
        self.log_opinions(market, "마감 판단" if closing else "판단", res)
        if not res or not res.ok:
            err = res.error if res else "응답 없음"
            if res and res.limit_hit:
                until = self.agent.cooldown_until.isoformat(timespec="seconds") if self.agent.cooldown_until else stamp()
                lead = "Codex" if self.cfg.codex.primary else "Claude"
                setattr(self.state, lead.lower() + "_cooldown_until", until)
                self.notify.send(f"⏸️ {lead} 사용 한도 도달 → {until[11:16]}까지 판단 쉼 "
                                 f"(보유 종목 손절·익절은 계속 자동)")
            else:
                self.notify.send(f"📌 [{MK_NAME[market]} 실행] 판단 실패 ({err[:120]}) → 이번 주기 매매 없음 "
                                 f"(보유 종목 손절·익절은 계속 자동)", push=False)
            self._save()
            return results
        d = res.data
        actions = d.get("actions") or []
        acts = [a for a in (actions if closing else actions[:6]) if isinstance(a, dict) and str(a.get("symbol", "")).strip()]
        names = self.names([str(a["symbol"]).strip().upper() if market == "US" else str(a["symbol"]).strip()
                            for a in acts])
        with self.lock:
            for a in acts:
                act = str(a.get("action", "")).upper()
                sym = str(a.get("symbol", "")).strip()
                if market_of(sym) != market:
                    results.append(f"{ACT_NAME.get(act, act)} {sym}: 다른 시장 종목이라 무시")
                    continue
                sym = sym.upper() if market == "US" else sym
                tag = f"{ACT_NAME.get(act, act)} {names[sym]}({sym})" if names.get(sym, sym) != sym else \
                    f"{ACT_NAME.get(act, act)} {sym}"
                why = str(a.get("reason", ""))[:200]
                try:
                    if act == "BUY":
                        src = "분봉신호" if quick else "마감판단" if closing else \
                            (EXT_NAME[self.ext_now(market)[0]] if self.ext_now(market) and not self.clock.open_now(market)
                             else "정기판단")
                        plan = self.plan_buy(dict(a, _source=src))
                        if plan.ok:
                            results.append(f"{tag}: {self.enter(plan, why, src)}")
                        else:
                            results.append(f"{tag}: 봇이 거절 (위험 규칙) — {plan.reason}")
                    elif act == "SELL":
                        if sym in self.sleeve(market).positions:
                            closed = self.exit_position(market, sym, f"AI 판단 매도: {why}")
                            results.append(f"{tag}: " + ("전량 매도 체결" if closed else "매도 미완료, 잔량 확인 대기"))
                        else:
                            results.append(f"{tag}: 보유 안 함")
                    elif act == "ADJUST":
                        results.append(f"{tag}: {self.adjust(market, sym, a, why)}")
                    elif act == "SWING":
                        results.append(f"{tag}: {self.swing(market, sym, why, closing, a)}")
                    else:
                        results.append(f"{tag}: 모르는 동작")
                except Exception as e:
                    results.append(f"{tag}: 오류 {e}")
            results += self.register_plans(market, d.get("plans") or [], replace=not quick and not closing)
            self.state.last_cycle[market] = {"time": stamp(), "summary": str(d.get("summary", ""))[:300],
                                             "watch": (d.get("watch") or [])[:8], "results": results}
            self._save()
        tools = f" · 도구 {len(res.tools)}회" if res.tools else ""
        agree = ("\n합의: " + " / ".join(res.notes)) if getattr(res, "notes", None) else ""
        lines = "\n".join("• " + r for r in results) if results else "• 이번엔 매매 없음"
        self.notify.send(f"📌 [{MK_NAME[market]} 실행 결과]\n{lines}", push=bool(results),
                         telegram=f"🤖 [{MK_NAME[market]} 판단 · {res.model} {res.seconds:.0f}초{tools}]\n"
                                  f"{d.get('summary', '')}{agree}\n{lines}")
        return results

    # ================================================================ 매수 · 매도
    def enter(self, plan: BuyPlan, reason: str, source: str = "정기판단") -> str:
        mk, scfg = plan.market, self.cfg.sleeve(plan.market)
        sleeve = self.sleeve(mk)
        if mk == "US":
            try:
                if not us_single_stock(plan.symbol, self.m.stock_info([plan.symbol]).get(plan.symbol, {})):
                    return "개별주 확인 실패로 매수 보류"
            except Exception:
                return "종목 유형 조회 실패로 매수 보류"
        name = self.name(plan.symbol)
        if scfg.net_target:
            # 마지막 주문 가능 가격과 호가 잔량만 재조회. 느린 AI/분봉 요청은 주문 경로 밖에서 완료.
            try:
                book = self.m.orderbook(plan.symbol)
                ask, bid = book.get("ask"), book.get("bid")
                if not (ask and bid and 0 < bid <= ask <= plan.limit and ask / bid - 1 <= 0.004):
                    return "최신 호가가 승인 범위를 이탈하여 매수 보류"
                if bid <= plan.stop:
                    return "최신 매수 호가가 손절 기준을 이탈하여 매수 보류"
                if sum(q for px, q in book.get("asks", []) if px <= plan.limit) < plan.qty:
                    return "지정가 내 매도 잔량이 부족하여 매수 보류"
                if sum(q for px, q in book.get("bids", []) if px >= bid * 0.996) < plan.qty:
                    return "청산 가능한 매수 호가 잔량 부족"
                if plan.trigger and bid < plan.trigger:
                    return "최신 매수 호가가 돌파 가격 아래로 복귀"
                if plan.expires and now_kst() >= plan.expires:
                    return "조건부 계획 만료"
                if not self._session_window(mk)[0] or not self.clock.open_now(mk):
                    return "정규장 진입 시간 종료"
            except Exception as e:
                return f"주문 직전 호가 확인 실패: {e}"
        try:
            fill = self.broker.buy(plan.symbol, plan.qty, plan.limit, wait_sec=scfg.entry_wait_sec)
        except Exception as e:
            self.notify.send(f"⚠️ 매수 주문 실패 {plan.symbol}: {e}")
            return f"주문 실패 {e}"
        if not fill:
            return f"{scfg.entry_wait_sec}초 안에 지정가 {fmt(mk, plan.limit)} 체결 안 됨 → 취소"
        pos = Position(plan.symbol, name, fill.price, fill.qty, plan.stop, plan.tp1, plan.tp2,
                       now_kst().isoformat(timespec="minutes"), cost_basis=fill.net / fill.qty, market=mk,
                       risk=plan.tier, tp1_qty=split_tp1(fill.qty, scfg.tp1_fraction), reason=reason)
        pos.initial_qty = fill.qty
        if scfg.net_target:
            pos.net_target = scfg.net_target
            pos.tp1 = pos.tp2 = net_exit_price(pos.cost_basis, fill.qty, scfg.net_target,
                                               plan.commission + scfg.sell_levy)
            pos.tp1_qty = fill.qty
            pos.opened = now_kst().isoformat(timespec="seconds")
        ext = None if self.clock.open_now(mk) else self.ext_now(mk)
        if ext:
            pos.session = ext[0]
            key = f"{mk}-{ext[1].day}-{ext[0]}"
            self._ext_entries[key] = self._ext_entries.get(key, 0) + 1
        sleeve.positions[plan.symbol] = pos
        sleeve.entries_today += 1
        self._save()
        if hasattr(self.broker, "confirm_fill_recorded"):
            self.broker.confirm_fill_recorded(fill)
        if self._local_only(pos):         # 국장 애프터: 토스 조건주문이 정규장에서만 발동 → 봇이 직접 감시
            pos.guard, pos.orders, protected = "local", [], False
        else:
            try:
                protected = self.broker.protect(pos, scfg.stop_limit_slip, 1)
            except Exception as e:
                if plan.symbol not in getattr(self.broker, "pending", {}):
                    raise
                protected = False
                self.notify.send(f"⚠️ 매수 체결 {plan.symbol} · 보호주문 등록 여부 미확정. 토스 주문내역 대조 필요 ({e})")
        self._save()
        self.ledger.record(fill, name, f"AI 매수 [{TIER_NAMES[plan.tier]}]"
                           f"{' [' + EXT_NAME[ext[0]] + ']' if ext else ''} {reason}")
        pct = lambda p: f"{p / fill.price - 1:+.1%}"
        tag = "실거래 체결" if self.broker.real else "가상 체결"
        guard = {"server": "토스 서버에 OCO 매도주문 등록 완료", "paper": "모의 OCO 등록",
                 "local": "봇이 10초마다 직접 감시 → 닿으면 지정가 매도 (애프터마켓은 서버 조건주문이 안 됨)"
                 if pos.session == "after" else "⚠️ 서버 조건주문 실패 → 봇이 직접 감시"}[pos.guard]
        if plan.symbol in getattr(self.broker, "pending", {}):
            guard = "⚠️ 보호주문 미확정 · 실계좌 대조 필요"
        notes = ("\n📝 " + " / ".join(plan.notes)) if plan.notes else ""
        level, rtxt = self.regime(mk)
        self.journal.write({"type": "entry", "market": mk, "symbol": plan.symbol, "name": name, "qty": fill.qty,
                            "price": fill.price, "stop": pos.stop, "tp1": pos.tp1, "tp2": pos.tp2, "tier": plan.tier,
                            "session": pos.session, "source": source, "regime": level, "regime_txt": rtxt,
                            "reason": reason, "notes": plan.notes, "real": self.broker.real})
        target_text = (f"예상 순익 +{pos.net_target:.1%} · {fmt(mk, pos.tp1)} 전량 지정가"
                       if pos.net_target else
                       f"1차 익절 {fmt(mk, pos.tp1)} ({pct(pos.tp1)}) {pos.tp1_qty}주 → 2차 {fmt(mk, pos.tp2)}")
        self.notify.send(
            f"🟢 매수 | {MK_NAME[mk]} {name}({plan.symbol})\n"
            f"{fill.qty}주 × {fmt(mk, fill.price)} = {money(fill.currency, fill.net)}  ({tag} · 위험 {TIER_NAMES[plan.tier]} · {source})\n"
            f"🎯 {target_text}\n"
            f"🛑 손절  {fmt(mk, pos.stop)} ({pct(pos.stop)}) · 최대 {money(fill.currency, -(fill.price - pos.stop) * fill.qty, True)}\n"
            f"💡 {reason}\n"
            f"⚙️ {guard}{notes}")
        self.write_balance()
        return f"{fill.qty}주 × {fmt(mk, fill.price)} 체결, {'자동 손절·익절 등록' if protected else '봇 직접 감시'}"

    def _record_exit(self, market: str, code: str, ex: Exit, label: str) -> float:
        sleeve = self.sleeve(market)
        p = sleeve.positions[code]
        if not p.initial_qty:
            trade = self.journal.open_trades.get((market, code))
            if trade and trade["qty"] - trade["sold"] == p.qty:
                p.initial_qty, p.realized_net = trade["qty"], trade["pnl"]
            else:
                p.initial_qty, p.review_scope = p.qty, "관리 기록이 있는 잔량 기준"
        name, entry, tp1_done = p.name, p.entry, p.tp1_done
        pnl = sleeve.record_exit(code, ex.fill.qty, ex.fill.net, stopped=(ex.kind == "STOP" and ex.fill.price < entry))
        self.ledger.record(ex.fill, name, label, pnl)
        mv = ex.fill.price / entry - 1 if entry else 0.0
        if ex.kind == "STOP":                     # 손절가에 닿았어도 수익이면 '손절'이 아님 (본전·따라 올린 손절가)
            title = ("💰 수익 확정 (따라 올린 손절가)" if tp1_done else "💰 수익 확정") if pnl > 0 and mv > 0.002 else \
                "⚪ 본전 정리" if mv >= -0.002 else "🔴 손절"
        else:
            title = {"TP1": "💰 순익 목표 익절" if p.net_target else "🟡 1차 익절 (절반 매도)", "TP2": "💰 2차 익절"}.get(ex.kind) or \
                ("💰 정리 (수익)" if pnl > 0 else "⚪ 정리" if pnl > -abs(entry * ex.fill.qty) * 0.002 else "🔴 정리 (손실)")
        closed = code not in sleeve.positions
        cur = ex.fill.currency
        msg = (f"{title} | {MK_NAME[market]} {name}({code})\n"
               f"{ex.fill.qty}주 × {fmt(market, ex.fill.price)} (매수가 대비 {mv:+.1%}) → {money(cur, pnl, True)}")
        if not closed:
            rest = sleeve.positions[code]
            msg += f"\n남은 {rest.qty}주 · 손절가 {fmt(market, rest.stop)} · 2차 익절 {fmt(market, rest.tp2)}"
        try:
            msg += (f"\n오늘 {MK_NAME[market]} {money(cur, sleeve.day_pnl(self.prices(market)), True)}"
                    f" · 전체 시드 {self.total_day_pct():+.2%}")
        except Exception:
            pass
        if label and ex.kind == "EXIT":
            msg += f"\n📝 {label}"
        p.realized_net += pnl
        review = None
        if closed and p.initial_qty:
            invested = (p.cost_basis or entry) * p.initial_qty
            net = p.realized_net
            opened = parse_stamp(p.opened)
            minutes = int((now_kst() - opened).total_seconds() / 60) if opened else None
            review = {"symbol": code, "reason": p.reason[:140], "exit": label, "hold_min": minutes,
                      "net_return": round(net / invested, 5), "net_pnl": round(net, 2),
                      "target": p.net_target, "carry_until_day": p.carry_until_day, "carry_reason": p.carry_reason}
            if p.review_scope:
                review["scope"] = p.review_scope
            msg += (f"\n거래 복기 · {p.initial_qty}주 · {minutes}분 보유 {p.review_scope}"
                    f"\n근거 {p.reason[:140]} · 청산 {label}"
                    f"\n매매비용 차감 순손익 {money(cur, net, True)} ({net / invested:+.2%})")
        self.notify.send(msg)
        self.journal.write({"type": "exit", "market": market, "symbol": code, "name": name, "kind": ex.kind,
                            "title": title, "qty": ex.fill.qty, "price": ex.fill.price, "pnl": pnl, "move": mv,
                            "label": label, "closed": closed, "review": review})
        g = self.cfg.guard
        if ex.kind == "STOP" and pnl < 0:
            sleeve.loss_streak += 1
            if sleeve.loss_streak >= g.loss_streak:
                until = now_kst() + timedelta(minutes=g.cooldown_min)
                sleeve.cooldown_until = until.isoformat(timespec="seconds")
                self.plans.get(market, {}).clear()
                self.notify.send(f"🧊 [{MK_NAME[market]}] 연속 손절 {sleeve.loss_streak}번 → {until:%H:%M}까지 신규 매수 쉼 "
                                 f"(조건부 계획도 취소, 그 뒤 다시 전체 +{self.cfg.sleeve(market).daily_target:.0%} 목표로)")
        elif pnl > 0:
            sleeve.loss_streak = 0
        if code not in sleeve.positions and (pnl > 0 or ex.kind in ("TP1", "TP2")) and not sleeve.halted:
            self.next_cycle[market] = now_kst()              # 단타: 익절로 끝나면 바로 다음 종목 발굴
            self.notify.send(f"🔁 [{MK_NAME[market]}] {name} 익절로 정리 → 다음 확인 때 바로 새 종목 찾기", push=False)
        if hasattr(self.broker, "confirm_fill_recorded"):
            self._save()
            self.broker.confirm_fill_recorded(ex.fill)
        return pnl

    def _handle_exits(self, market: str, code: str, exits: List[Exit]) -> bool:
        """체결 반영. 1차 익절이면 손절가를 본전으로. 다시 보호해야 하면 True."""
        scfg = self.cfg.sleeve(market)
        sleeve = self.sleeve(market)
        again = False
        for ex in exits:
            if code not in sleeve.positions:
                break
            p = sleeve.positions[code]
            label = {"TP1": f"1차 익절가 {fmt(market, p.tp1)} 도달", "TP2": f"2차 익절가 {fmt(market, p.tp2)} 도달",
                     "STOP": f"손절가 {fmt(market, p.stop)} 도달"}.get(ex.kind, "정리")
            self._record_exit(market, code, ex, label)
            if ex.kind == "TP1" and code in sleeve.positions:
                p = sleeve.positions[code]
                old = p.stop
                p.tp1_done, p.stop = True, breakeven(p, scfg.breakeven_buffer)
                self.notify.send(f"🔼 {p.name}({code}) 남은 {p.qty}주 손절가 {fmt(market, old)} → {fmt(market, p.stop)} (본전)")
                again = True
        return again

    def _local_only(self, p: Position) -> bool:
        """국장 애프터마켓에서 산 종목은 정규장이 열리기 전까지 서버 조건주문이 발동 안 함 → 봇이 직접."""
        return p.session == "after" and self.broker.real and not self.clock.open_now("KR")

    def _sell(self, market: str, code: str, qty: int, price: float = 0.0):
        """정규장: 시장가. 정규장 밖(프리·애프터): 시장가가 안 돼서 현재가 -1.5% 지정가."""
        if self.clock.open_now(market) or not self.ext_now(market):
            return self.broker.sell(code, qty)
        price = price or self.prices(market).get(code, 0)
        if price <= 0:
            return self.broker.sell(code, qty)
        return self.broker.sell(code, qty, limit=floor_px(market, price * (1 - self.cfg.ext.sell_slip)))

    def reprotect(self, market: str, code: str, expire_days: int = 1) -> None:
        p = self.sleeve(market).positions.get(code)
        if not p:
            return
        if self._local_only(p):
            self.broker.unprotect(p)
            p.guard, p.orders = "local", []
            return
        self.broker.unprotect(p)
        if p.qty > 0:
            self.broker.protect(p, self.cfg.sleeve(market).stop_limit_slip, expire_days)

    def exit_position(self, market: str, code: str, reason: str) -> bool:
        sleeve = self.sleeve(market)
        p = sleeve.positions.get(code)
        if not p:
            return False
        price = self.prices(market).get(code, 0)
        if code in getattr(self.broker, "pending", {}):
            return False
        if p.orders:                                        # 그사이 서버에서 체결된 게 있으면 먼저 반영
            try:
                exits, _ = self.broker.poll_exits(p, price, self.cfg.sleeve(market))
                self._handle_exits(market, code, exits)
            except Exception as e:
                self.notify.send(f"체결 확인 대기 {code} · {e}", push=False)
                return False
        p = sleeve.positions.get(code)
        if not p:
            return True
        self.broker.unprotect(p)
        qty = p.qty
        if self.broker.real:
            try:
                qty = min(qty, int(self.broker.holdings(market).get(code, 0)))
            except Exception:
                pass
        fill = None
        try:
            fill = self._sell(market, code, qty, price) if qty > 0 else None
        except Exception as e:
            self.notify.send(f"⚠️ 매도 주문 실패 {p.name}({code}): {e}")
        if fill:
            self._record_exit(market, code, Exit("EXIT", fill), reason)
        if code in sleeve.positions:                       # 다 못 팔았으면 남은 물량 다시 보호
            if qty <= 0:
                del sleeve.positions[code]
            else:
                if code not in getattr(self.broker, "pending", {}):
                    self.notify.send(f"⚠️ {p.name}({code}) 매도 미완료 → 남은 물량 다시 보호하고 다음 확인 때 재시도")
                    self.reprotect(market, code)
        self._save()
        self.write_balance()
        return fill is not None and code not in sleeve.positions

    def adjust(self, market: str, code: str, req: dict, why: str) -> str:
        p = self.sleeve(market).positions.get(code)
        if not p:
            return "보유 안 함"
        price = self.prices(market).get(code, 0) or p.entry
        changes, notes = plan_adjust(p, req, price)
        if not changes:
            return "변경 없음 (" + "; ".join(notes) + ")"
        for k, v in changes.items():
            setattr(p, k, v)
        self.reprotect(market, code, 8 if p.mode == "SWING" else 1)
        self._save()
        txt = ", ".join(f"{k} → {fmt(market, v)}" for k, v in changes.items())
        self.notify.send(f"🔧 [{MK_NAME[market]}] {p.name}({code}) {txt} · {why}")
        return txt + (f" ({'; '.join(notes)})" if notes else "")

    def swing(self, market: str, code: str, why: str, closing: bool, proposal: dict = None) -> str:
        p = self.sleeve(market).positions.get(code)
        if not p:
            return "보유 안 함"
        if p.mode == "KEEP":
            return "원래 보유 종목(KEEP)은 이미 당일 정리 안 함"
        if code == "114800":
            return "순익 단타는 당일 청산"
        if not closing:
            return "다음 날로 넘길지는 마감 판단 때만"
        if p.net_target:
            proposal = proposal or {}
            catalyst, source = (str(proposal.get(k) or "").strip() for k in ("catalyst", "source"))
            if p.mode != "DAY" or proposal.get("reviewed_by") != "Claude" or not catalyst or not source:
                return "익일 보유 미승인 (당일 종목·호재·출처·Claude 승인 필요)"
            now = now_kst()
            session = self.clock.open_now(market, now)
            if not session or not (self.cfg.us_filter.exit_before_close_min < session.minutes_to_close(now)
                                   <= self.cfg.us_filter.closing_review_before_min):
                return "익일 보유 마감 심사 시간 종료"
            following = self.clock.next_session(session, now)
            if not following or not following.day or self.clock.source.get(market) != "토스 장 운영 정보":
                return "다음 정규장 일정 확인 대기"
            if code in getattr(self.broker, "pending", {}) or p.guard not in ("paper", "server"):
                return "보호주문 확인 대기"
            days = (following.close.date() - now.date()).days + 1
            self.reprotect(market, code, days)
            if p.guard not in ("paper", "server") or sum(g["qty"] for g in p.orders) != p.qty:
                return "익일 보호주문 등록 실패 · 당일 정리 대상"
            p.mode, p.carry_until_day = "SWING", following.day
            p.carry_reason = f"{catalyst} · {source}"[:500]
            self._save()
            self.notify.send(f"🌙 {code} 익일 보유 승인 · {following.day} 정규장 마감 전까지\n{p.carry_reason}")
            return "다음 거래일까지 보유 승인"
        return self._carry(market, code, f"AI 판단: {why}")

    def _carry(self, market: str, code: str, why: str) -> str:
        """오늘 안 팔고 다음 날로 (손절·익절 주문은 그대로 서버에, 최대 N 거래일)."""
        p = self.sleeve(market).positions.get(code)
        if p and p.net_target:
            return "익일 보유는 호재 검증과 마감 승인 필요"
        if not p or p.mode != "DAY":
            return "이미 다음 날로 넘김" if p else "보유 안 함"
        p.mode = "SWING"
        self.reprotect(market, code, 8)
        self._save()
        price = self.prices(market).get(code) or p.entry
        self.notify.send(f"🌙 다음 날로 | {MK_NAME[market]} {p.name}({code}) {p.qty}주 (지금 {price / p.entry - 1:+.1%})\n"
                         f"🛑 손절 {fmt(market, p.stop)} · 🎯 익절 {fmt(market, p.tp2 if p.tp1_done else p.tp1)} 그대로 걸어둠 · "
                         f"최대 {self.cfg.swing.max_hold_days}거래일\n📝 {why}")
        return "다음 날로 넘김"

    # ================================================================ 감시 (매 틱)
    def monitor(self, market: str, now: datetime = None) -> None:
        now = now or now_kst()
        sleeve, scfg = self.sleeve(market), self.cfg.sleeve(market)
        if not sleeve.positions:
            return
        prices = self.prices(market)
        with self.lock:
            for code, p in list(sleeve.positions.items()):
                if code in getattr(self.broker, "pending", {}):
                    continue
                price = prices.get(code, 0)
                if p.guard in ("server", "paper"):
                    exits, again = self.broker.poll_exits(p, price, scfg)
                    again = self._handle_exits(market, code, exits) or again
                    if again and code in sleeve.positions:
                        self.reprotect(market, code, 8 if sleeve.positions[code].mode == "SWING" else 1)
                elif price > 0:
                    self._local_guard(market, code, price)
                    p = sleeve.positions.get(code)
                    if p and self.broker.real and not self._local_only(p) and now >= self._protect_retry.get(code, now):
                        self._protect_retry[code] = now + timedelta(minutes=5)
                        if self.broker.protect(p, scfg.stop_limit_slip, 1):
                            self.notify.send(f"✅ {p.name}({code}) 서버 조건주문 등록 성공 → 토스가 손절·익절 처리")
                p = sleeve.positions.get(code)
                if p and p.tp1_done and self.cfg.guard.trail and price > 0:
                    try:
                        self._trail(market, code, p, price, now)
                    except Exception as e:
                        print(f"(따라 올리는 손절 오류 {code}: {e})", flush=True)
            self._update_day(market, prices)
            self._save()
        if self.broker.real and now >= self._next_sync.get(market, now):
            self._next_sync[market] = now + timedelta(minutes=5)
            self.sync_holdings(market)

    def _trail(self, market: str, code: str, p: Position, price: float, now: datetime) -> None:
        """1차 익절 뒤: 손절가를 최근 완성된 1분봉 저점 바로 아래로 계속 올림 (내리지는 않음). 1분에 한 번."""
        g = self.cfg.guard
        key = f"trail-{market}-{code}"
        nxt = self.__dict__.setdefault("_trail_next", {}).get(key)
        if nxt and now < nxt:
            return
        self._trail_next[key] = now + timedelta(minutes=1)
        bars = self.m.minutes(code, g.trail_bars + 1)
        done = bars[-(g.trail_bars + 1):-1]
        if len(done) < g.trail_bars:
            return
        new = floor_px(market, min(c.low for c in done) * 0.999)
        if new <= p.stop * (1 + g.trail_min_step) or new >= price * (1 - g.trail_gap):
            return
        old, p.stop = p.stop, new
        if p.guard in ("server", "paper"):
            self.reprotect(market, code, 8 if p.mode == "SWING" else 1)
        self.notify.send(f"🔼 [{MK_NAME[market]}] {p.name}({code}) 따라 올리는 손절 {fmt(market, old)} → {fmt(market, new)} "
                         f"(최근 {g.trail_bars}분 저점 아래 · 수익 {new / p.entry - 1:+.1%} 확보)", push=False)

    def _local_guard(self, market: str, code: str, price: float) -> None:
        """서버 조건주문이 없을 때 봇이 직접: 가격 보고 시장가 매도."""
        sleeve, scfg = self.sleeve(market), self.cfg.sleeve(market)
        p = sleeve.positions[code]
        kind, qty = None, 0
        if price <= p.stop:
            kind, qty = "STOP", p.qty
        elif not p.tp1_done and price >= p.tp1:
            kind, qty = "TP1", (p.qty if p.qty == 1 or p.tp1_qty >= p.qty or p.tp1_qty <= 0 else p.tp1_qty)
        elif p.tp1_done and price >= p.tp2:
            kind, qty = "TP2", p.qty
        if not kind:
            return
        try:
            if p.net_target and kind in ("TP1", "TP2"):
                fill = self.broker.sell(code, qty, limit=p.tp1)
            else:
                fill = self._sell(market, code, qty, price)
        except Exception as e:
            self.notify.send(f"⚠️ 매도 주문 실패 {p.name}({code}): {e} → 다음 확인 때 다시 시도")
            return
        if fill:
            self._handle_exits(market, code, [Exit(kind, fill)])

    def total_day_pct(self, prices: Dict[str, Dict[str, float]] = None) -> float:
        """전체 시드(원화 + 달러를 원화로) 기준 오늘 손익률."""
        us = self.sleeve("US")
        if self.cfg.us.net_target and "US" in self.cfg.markets and us.account_base_usd > 0:
            pnl = 0.0
            for mk in self.cfg.markets:
                sl = self.sleeve(mk)
                if sl.day == us.day:
                    marks = (prices or {}).get(mk)
                    value = sl.day_pnl(marks if marks is not None else self.prices(mk)) - sl.opening_pnl
                    pnl += value if mk == "US" else value / us.base_fx if us.base_fx > 0 else 0
            return pnl / us.account_base_usd
        fx = self.fx()
        pnl = start = 0.0
        for mk in self.cfg.markets:
            sl = self.sleeve(mk)
            k = 1.0 if mk == "KR" else fx
            pr = (prices or {}).get(mk)
            pnl += sl.day_pnl(pr if pr is not None else self.prices(mk)) * k
            start += sl.start_budget * k
        return pnl / start if start > 0 else 0.0

    def _update_day(self, market: str, prices: Dict[str, float]) -> None:
        sl, scfg = self.sleeve(market), self.cfg.sleeve(market)
        day = sl.day_pct(prices)
        total = self.total_day_pct({market: prices})
        if not sl.target_hit and total >= scfg.daily_target:
            for mk in self.cfg.markets:
                self.sleeve(mk).target_hit = True
            self.notify.send(f"🎯 오늘 목표 달성: 전체 시드 {total:+.2%} → 이후 진입은 수량 절반, "
                             f"전체 +{scfg.target_floor:.1%} 밑으로 밀리면 신규 진입 중단")
        if not sl.halted:
            if day <= -scfg.daily_loss_limit:
                sl.halted = f"하루 손실 한도 도달 ({day:+.2%})"
            elif sl.target_hit and total < scfg.target_floor:
                for mk in self.cfg.markets:
                    self.sleeve(mk).halted = self.sleeve(mk).halted or \
                        f"목표 달성 후 전체 이익이 {total:+.2%} 로 줄어 번 돈 지키기"
            if sl.halted:
                self.notify.send(f"⛔ [{MK_NAME[market]}] 오늘 신규 진입 중단: {sl.halted} (보유 종목 자동 손절·익절은 유지)")

    # ================================================================ 시간별 일
    def _leftovers(self, market: str, s: Session, now: datetime) -> None:
        """이전 세션에서 남은 당일 포지션(봇이 꺼져 있었던 경우 등) / 기한 지난 스윙 정리."""
        for code, p in list(self.sleeve(market).positions.items()):
            opened = parse_stamp(p.opened)
            first = min(t for t in (s.day_open, s.pre_open, s.open) if t)            # 데이·프리마켓 매수는 그날 것
            old = opened is not None and opened < first - timedelta(hours=1)
            if p.carry_until_day:
                if s.day > p.carry_until_day:
                    self.exit_position(market, code, "익일 보유 기한 경과")
            elif p.mode == "DAY" and old:
                self.exit_position(market, code, "이전 장에서 남은 당일 포지션 정리")
            elif p.mode == "SWING" and p.swing_days >= self.cfg.swing.max_hold_days:
                self.exit_position(market, code, f"스윙 {p.swing_days}일 보유 기한")
            elif p.mode in ("SWING", "KEEP") and old:
                if p.guard == "paper":
                    p.last_check = s.open.isoformat(timespec="seconds")   # 밤사이 분봉은 건너뛰고 오늘부터 확인
                elif self.broker.real:
                    self.reprotect(market, code, 8)                      # 서버 조건주문 만료일 연장

    def force_exit(self, market: str, swing_too: bool = False, only: str = None, session_day: str = "") -> None:
        """마감 정리: 수익 중이면 판다 (당일 판매). 손실 중이면 손해 보고 팔지 않고 다음 날로 (손절가는 그대로)."""
        prices = self.prices(market)
        for code, p in list(self.sleeve(market).positions.items()):
            if only and p.session != only:
                continue
            due = bool(p.carry_until_day and p.carry_until_day <= session_day)
            if not (p.mode == "DAY" or due or (swing_too and p.mode == "SWING")):
                continue
            price = prices.get(code) or 0
            if price and price < p.entry * 1.002 and p.mode == "DAY" and not p.net_target and code != "114800":
                self._carry(market, code, "마감 전 손실 중 → 손해 보고 팔지 않음 (손절가에 닿으면 그때 정리)")
            else:
                self.exit_position(market, code, "익일 보유 기한 종료" if due else "마감 정리")

    def _once(self, key: str) -> bool:
        if key in self.done:
            return False
        self.done.add(key)
        return True

    def tick(self, now: datetime = None) -> None:
        now = now or now_kst()
        self._collect_job()
        for mk in self.cfg.markets:
            ext = self.ext_now(mk, now)
            if ext:
                try:
                    self._ext_tick(mk, ext[0], ext[1], now)
                except Exception as e:
                    print(f"({EXT_NAME[ext[0]]} 처리 오류 {mk}: {e})", flush=True)
                continue
            s = self.clock.session(mk, now)
            if not s:
                continue
            ccfg = self.cfg.claude
            pre = s.open - timedelta(minutes=ccfg.brief_before_open_min)
            if now < pre:
                continue
            sl = self.sleeve(mk)
            if sl.day != s.day:
                self._new_day(mk, s)
            agent_ok = self.agent is not None and self.agent.available and not self.agent.cooling(now)
            # 장전 브리핑
            if agent_ok and now < s.open + timedelta(minutes=30) and not self._busy() \
                    and self.state.brief.get(mk, {}).get("day") != s.day and self._once(f"{mk}-{s.day}-brief"):
                try:
                    self.start_brief(mk, s)
                except Exception as e:
                    self.notify.send(f"⚠️ 브리핑 준비 오류: {e}")
            if not s.is_open(now):
                continue
            self._open_sessions[mk] = s
            if self._once(f"{mk}-{s.day}-leftovers"):
                self._leftovers(mk, s, now)
            try:
                self.monitor(mk, now)
            except Exception as e:
                print(f"(감시 오류 {mk}: {e})", flush=True)
            try:
                self.check_plans(mk, now)
            except Exception as e:
                print(f"(조건부 계획 확인 오류 {mk}: {e})", flush=True)
            # 마감 처리
            if mk == "KR":
                t = self.cfg.kr_time
                closing_at, exit_at = _hm(t.closing_review, s.open), _hm(t.force_exit, s.open)
                exit_at = min(exit_at, s.close - timedelta(minutes=15))
                closing_at = min(closing_at, exit_at - timedelta(minutes=15))
                if now >= closing_at and sl.positions and agent_ok and not self._busy() \
                        and self._once(f"KR-{s.day}-closing"):
                    self.start_cycle("KR", closing=True)
                    continue
            else:
                exit_at = s.close - timedelta(minutes=self.cfg.us_filter.exit_before_close_min)
                closing_at = s.close - timedelta(minutes=self.cfg.us_filter.closing_review_before_min)
                if now >= closing_at and now < exit_at and any(p.mode == "DAY" for p in sl.positions.values()) \
                        and agent_ok and not self._busy() and self._once(f"US-{s.day}-closing"):
                    self.start_cycle("US", closing=True)
                    continue
            if now >= exit_at:
                if any(p.mode == "DAY" or (p.carry_until_day and p.carry_until_day <= s.day)
                       for p in sl.positions.values()) and now >= self._exit_retry.get(mk, now):
                    self._exit_retry[mk] = now + timedelta(minutes=1)     # 못 판 게 남으면 1분마다 다시
                    self.force_exit(mk, session_day=s.day)
                continue
            # 장중 판단 주기
            if not agent_ok or self._busy():
                continue
            interval = self.cfg.us_cycle_min if mk == "US" and self.cfg.us_cycle_min else ccfg.interval_min
            if mk in self._kick:                                     # 켜자마자 한 번 바로 판단
                self._kick.discard(mk)
                self.next_cycle[mk] = now + timedelta(minutes=interval)
                self.start_cycle(mk)
                continue
            ok, _ = self.entry_window(mk, now)
            want_entries = ok and not sl.halted and self.cfg.sleeve(mk).has_slot(sl.active_count())
            due = self.next_cycle.get(mk, now) <= now
            if want_entries and not (mk == "US" and self.cfg.us_scan and due) and self._try_signals(mk, now):          # 분봉 신호 → 바로 판단
                continue
            if not (want_entries or sl.positions):
                continue
            nxt = self.next_cycle.get(mk)
            if nxt and now < nxt:
                continue
            self.next_cycle[mk] = now + timedelta(minutes=interval)
            try:
                self.start_cycle(mk)
            except Exception as e:
                self.notify.send(f"⚠️ 판단 준비 오류: {e}")
        # 장 마감 후: 오늘 결과 알림 (+ 국장은 분봉 저장: 나중에 판단 검증·백테스트용)
        for mk, s in list(self._open_sessions.items()):
            if now >= s.close + timedelta(minutes=20 if mk == "KR" else 5):
                del self._open_sessions[mk]
                if self._once(f"{mk}-{s.day}-summary"):
                    if mk == "KR":
                        self.collect()
                    self.summary(mk)
                    if mk == "US" and self.cfg.us.net_target and hasattr(self.m, "session_minutes"):
                        threading.Thread(target=self._replay_report, daemon=True, name="us-backtest").start()

    def _new_day(self, mk: str, s: Session, note: str = "") -> None:
        sl = self.sleeve(mk)
        try:
            budget, _ = self.budget(mk)
        except Exception:
            budget = 0.0
        sl.new_day(s.day, budget)
        sl.opening_pnl = sl.open_pnl(self.prices(mk))
        goal = ""
        if mk == "US" and self.cfg.us.net_target:
            try:
                base = self._account_base()
                goal = f" · 토스 추정 총자산 ${base:,.2f} · 하루 2% 목표 ${base * self.cfg.us.daily_target:,.2f}"
            except (OSError, RuntimeError, ValueError) as err:
                goal = f" · 총자산 조회 보류 ({err})"
        self.next_cycle.pop(mk, None)
        self._save()
        cur = currency_of(mk)
        self.notify.send(f"🌅 [{MK_NAME[mk]}] {s.day} {note}세션 {s.open:%H:%M}~{s.close:%H:%M} · 운용 자금 {money(cur, budget)} "
                         f"(보통 등급 손실 예산 {money(cur, budget * self.cfg.sleeve(mk).risk_per_trade)}){goal}")

    def _ext_tick(self, mk: str, kind: str, s: Session, now: datetime) -> None:
        """미장 프리마켓 / 국장 애프터마켓: 한 종목씩, Opus 로 깊게 판단."""
        sl, e = self.sleeve(mk), self.cfg.ext
        if sl.day != s.day:
            self._new_day(mk, s, {"pre": "프리마켓부터 · ", "day": "데이마켓부터 · "}.get(kind, ""))
        if self._once(f"{mk}-{s.day}-{kind}-start") and not self.cfg.sleeve(mk).net_target:
            start, end, exit_at = self._ext_bounds(mk, kind, s)
            self.notify.send(f"🌙 [{MK_NAME[mk]} {EXT_NAME[kind]}] 시작 · 진입 {start:%H:%M}~{end:%H:%M} · 한 번에 1종목, 소액"
                             + (f" · {exit_at:%H:%M} 전량 정리" if exit_at else " · 산 종목은 정규장까지 이어서 관리"),
                             push=False)
        try:
            self.monitor(mk, now)
        except Exception as ex:
            print(f"(감시 오류 {mk}: {ex})", flush=True)
        try:
            self.check_plans(mk, now)
        except Exception as ex:
            print(f"(조건부 계획 확인 오류 {mk}: {ex})", flush=True)
        agent_ok = self.agent is not None and self.agent.available and not self.agent.cooling(now)
        if kind == "pre" and agent_ok and not self._busy() \
                and now >= s.open - timedelta(minutes=self.cfg.claude.brief_before_open_min) \
                and self.state.brief.get(mk, {}).get("day") != s.day and self._once(f"{mk}-{s.day}-brief"):
            self.start_brief(mk, s)                            # 정규장 20분 전 브리핑은 프리마켓 중에도 그대로
            return
        if self.cfg.sleeve(mk).net_target:
            return
        if kind == "after" and now >= self._exit_retry.get(mk, now):   # 정규장에서 못 판 당일 종목
            left = [c for c, p in sl.positions.items() if p.mode == "DAY" and not p.session]
            if left:
                self._exit_retry[mk] = now + timedelta(minutes=1)
                for code in left:
                    self.exit_position(mk, code, "당일 정리 시한 (정규장에서 못 판 물량)")
        _, _, exit_at = self._ext_bounds(mk, kind, s)
        if exit_at and now >= exit_at:                         # 국장 애프터: 19:45 정리 (오버나이트 안 함)
            if self._ext_positions(mk) and now >= self._exit_retry.get(mk, now):
                self._exit_retry[mk] = now + timedelta(minutes=1)
                self.force_exit(mk, only="after")
            return
        if not agent_ok or self._busy():
            return
        if mk in self._kick:
            self._kick.discard(mk)
            self.next_cycle[mk] = now + timedelta(minutes=e.interval_min)
            self.start_cycle(mk, ext=kind)
            return
        ok, _ = self.entry_window(mk, now)
        if ok and not sl.halted and self._try_signals(mk, now, kind):
            return
        if not (ok and not sl.halted) and not self._ext_positions(mk):
            return
        nxt = self.next_cycle.get(mk)
        if nxt and now < nxt:
            return
        self.next_cycle[mk] = now + timedelta(minutes=e.interval_min)
        try:
            self.start_cycle(mk, ext=kind)
        except Exception as ex:
            self.notify.send(f"⚠️ {EXT_NAME[kind]} 판단 준비 오류: {ex}")

    def _after_note(self, mk: str, s: Session) -> str:
        if mk != "KR" or not self.cfg.ext.kr_aftermarket:
            return ""
        if not s.after_close:
            return " (토스가 오늘 애프터마켓 시간을 안 줌 → 애프터 매매 없음)"
        start, end, exit_at = self._ext_bounds(mk, "after", s)
        return f" → 애프터마켓 ~{s.after_close:%H:%M} (매수 {start:%H:%M}~{end:%H:%M}, {exit_at:%H:%M} 정리)"

    def status_line(self, now: datetime = None) -> str:
        """조용할 때 '살아 있음 + 다음에 뭘 하는지' 한 줄."""
        now = now or now_kst()
        lines = [f"⏳ 봇 정상 동작 중 ({now:%H:%M}) — 할 일이 생기면 바로 여기에 적힙니다"]
        for mk in self.cfg.markets:
            sl = self.sleeve(mk)
            held = f"보유 {len(sl.positions)}종목 관리 중" if sl.positions else "보유 없음"
            ext = self.ext_now(mk, now)
            s = self.clock.session(mk, now)
            if ext:
                ok, why = self.entry_window(mk, now)
                nxt = self.next_cycle.get(mk)
                lines.append(f"{MK_NAME[mk]}: {EXT_NAME[ext[0]]} 중 · " + ("매수 가능" if ok else f"신규 매수 안 함 ({why})")
                             + (f" · 다음 판단 {nxt:%H:%M}" if nxt and nxt > now else "") + f" · {held}")
            elif s and s.is_open(now):
                ok, why = self.entry_window(mk, now)
                nxt = self.next_cycle.get(mk)
                lines.append(f"{MK_NAME[mk]}: 장중 · " + ("매수 가능" if ok and not sl.halted else
                                                         f"신규 매수 안 함 ({sl.halted or why})")
                             + (f" · 다음 판단 {nxt:%H:%M}" if nxt and nxt > now else "") + f" · {held} · 정규장 마감 {s.close:%H:%M}"
                             + self._after_note(mk, s))
            elif s:
                e = self.cfg.ext
                nxt_txt = ""
                if mk == "US" and e.us_daymarket and s.day_open and s.day_open > now:
                    nxt_txt = f"데이마켓 {s.day_open:%m-%d %H:%M} (매수는 {s.day_open + timedelta(minutes=e.day_first_min):%H:%M}부터) · "
                elif mk == "US" and e.us_premarket and s.pre_open and s.pre_open > now:
                    nxt_txt = f"프리마켓 {s.pre_open:%m-%d %H:%M} (매수는 {s.pre_open + timedelta(minutes=e.us_first_min):%H:%M}부터) · "
                lines.append(f"{MK_NAME[mk]}: 장 닫힘 · 다음 {nxt_txt}정규장 {s.open:%m-%d %H:%M} · {held}"
                             + (self._after_note(mk, s) if mk == "KR" else ""))
            else:
                lines.append(f"{MK_NAME[mk]}: 24시간 안에 장 없음 (휴장) · {held}")
        if self.agent is not None and getattr(self.agent, "cooldown_until", None) and self.agent.cooling(now):
            lines.append(f"주 판단 AI 사용 한도로 {self.agent.cooldown_until:%H:%M}까지 판단 쉼")
        return "\n".join(lines)

    def summary(self, market: str) -> None:
        sl = self.sleeve(market)
        prices = self.prices(market)
        cur = "KRW" if market == "KR" else "USD"
        self.notify.send(f"📊 [{MK_NAME[market]} 오늘 마감] 손익 {money(cur, sl.day_pnl(prices), True)} "
                         f"({sl.day_pct(prices):+.2%}) · 매수 {sl.entries_today}회"
                         + (" · 목표 달성 🎯" if sl.target_hit else "") + "\n" + self.write_balance())

    def _replay_report(self):
        try:
            from .us_replay import report
            text = report(self.home, market=self.m)
            self.notify.send("📊 " + text)
        except Exception as err:
            self.notify.send(f"미장 백테스트 보류 ({type(err).__name__}). backtest --sync 로 다시 조회하세요.")

    def collect(self) -> None:
        codes = sorted(self.seen["KR"] | set(self.sleeve("KR").positions))
        if not codes or not hasattr(self.m, "minute_raw"):
            return
        try:
            n = collect_day(self.m, codes, self.home.parent)
            print(f"[{now_kst():%H:%M}] 분봉 저장: {n}/{len(codes)}종목 → {self.home.parent / 'minute'}", flush=True)
        except Exception as e:
            print(f"(분봉 저장 실패: {e})", flush=True)

    # ================================================================ 공통
    def write_balance(self) -> str:
        sleeves = []
        for mk in self.cfg.markets:
            sl = self.sleeve(mk)
            prices = self.prices(mk)
            try:
                cash = float(self.broker.cash(mk))
            except Exception:
                cash = 0.0
            sleeves.append({"market": mk, "cash": cash, "positions": sl.positions, "prices": prices,
                            "day_pnl": sl.day_pnl(prices), "start_budget": sl.start_budget,
                            "target_hit": sl.target_hit, "halted": sl.halted})
        try:
            return self.ledger.write_balance(sleeves, self.fx())
        except Exception as e:
            return f"(잔고 파일 쓰기 실패: {e})"

    def _save(self) -> None:
        with self.lock:
            self.state.save(self.state_path)

    # ================================================================ 재시작 이어가기
    def _order_line(self, mk: str, p: Position) -> str:
        return (f"{p.name}({p.code}) {p.qty}주 · 평단 {fmt(mk, p.entry)} · 손절 {fmt(mk, p.stop)} · "
                f"1차 {fmt(mk, p.tp1)}{'(완료)' if p.tp1_done else ''} · 2차 {fmt(mk, p.tp2)} · "
                f"{ {'DAY': '당일', 'SWING': '스윙', 'KEEP': '원래 보유'}.get(p.mode, p.mode)}")

    def reconcile(self, adopt: bool = False) -> str:
        """시작할 때 실제 계좌를 보고 이전 상태에서 이어간다.
          1) 꺼져 있던 동안 서버 손절·익절이 체결됐으면 장부에 반영 (1차 익절이면 손절가 본전으로)
          2) 봇이 기억하는 보유 수량을 실제 보유와 맞춤 (직접 팔았으면 관리 목록에서 제외)
          3) 토스 서버에 손절·익절 주문이 살아 있는지 확인 → 없거나 수량이 안 맞으면 다시 등록
          4) 봇이 산 게 아닌 보유 종목은 알려만 줌 (--adopt 면 봇이 손절·익절 걸고 관리)
        반환: 시작 보고 문구."""
        pending = getattr(self.broker, "pending", {})
        report = [f"⚠️ 미확정 주문 있음 · 신규 매수 중단 · 토스 계좌 대조 필요 {pending}"] if pending else []
        for mk in self.cfg.markets:
            sleeve, scfg = self.sleeve(mk), self.cfg.sleeve(mk)
            cur = currency_of(mk)
            try:
                held = self.broker.positions(mk)
                opens = self.broker.open_conditionals() if self.broker.real else []
                cash = float(self.broker.cash(mk))
            except Exception as e:
                report.append(f"[{MK_NAME[mk]}] ⚠️ 계좌 조회 실패: {e} → 기억하는 상태로 계속")
                continue
            by_sym: Dict[str, list] = {}
            for o in opens:
                by_sym.setdefault(o["symbol"], []).append(o)
            prices = self.prices(mk)
            lines = []
            for code, p in list(sleeve.positions.items()):
                if code in pending:
                    continue
                name, again = p.name, False
                if p.orders:                                    # 1) 꺼져 있던 동안 체결
                    try:
                        exits, again = self.broker.poll_exits(p, prices.get(code, 0), scfg)
                        if exits:
                            lines.append(f"  · {name}: 꺼져 있던 동안 " + ", ".join(
                                f"{KIND_NAME.get(e.kind, e.kind)} {e.fill.qty}주 × {fmt(mk, e.fill.price)}" for e in exits))
                        again = self._handle_exits(mk, code, exits) or again
                    except Exception as e:
                        lines.append(f"  · {name}: 체결 확인 실패 ({e})")
                        continue
                p = sleeve.positions.get(code)
                if not p:
                    continue
                if any(g.get("triggered") and g["triggered"] not in p.seen for g in p.orders):
                    lines.append(f"  · {name}: 발동된 주문 체결 확정 대기")
                    continue
                have = int(held.get(code, {}).get("qty", 0))     # 2) 실제 보유와 비교
                if have <= 0:
                    self.broker.unprotect(p)
                    del sleeve.positions[code]
                    lines.append(f"  · {name}({code}): 계좌에 없음 → 관리 목록에서 제외 (직접 팔았거나 그사이 체결)")
                    continue
                if have < p.qty:
                    lines.append(f"  · {name}: 봇 기록 {p.qty}주 → 실제 {have}주로 맞춤")
                    p.qty, again = have, True
                if self.broker.real:                            # 3) 서버 주문 확인
                    live = {o["id"] for o in by_sym.get(code, [])}
                    alive = [g for g in p.orders if g["id"] in live]
                    if len(alive) != len(p.orders) or sum(g["qty"] for g in alive) != p.qty:
                        again = True
                    known = {g["id"] for g in alive}
                    for o in by_sym.get(code, []):              # 기록 직전에 꺼져서 남은 봇 주문 → 정리
                        if o["id"] not in known and o["sell"] and any(
                                abs(t - lv) < 1e-6 for t in o["triggers"] for lv in (p.stop, p.tp1, p.tp2)):
                            self.broker.cancel_conditional(o["id"])
                            again = True
                status = "확인 ✅"
                if again or not p.orders:
                    self.reprotect(mk, code, 1 if p.mode == "DAY" else 8)
                    status = "다시 등록 🔁"
                guard = {"server": f"토스 서버 손절·익절 {status}", "paper": f"모의 손절·익절 {status}",
                         "local": "⚠️ 서버 등록 실패 → 봇이 직접 감시"}.get(p.guard, p.guard)
                lines.append(f"  · {self._order_line(mk, p)} · {guard}")
            for code, h in held.items():                       # 4) 봇이 관리 안 하는 보유
                if code in sleeve.positions or h.get("qty", 0) < 1:
                    continue
                theirs = [o for o in by_sym.get(code, []) if o["sell"]]
                if adopt and not theirs and code not in pending:
                    lines.append(self.adopt(mk, code, h))
                    continue
                nm = h.get("name") or self.name(code)
                if theirs:
                    tag = "직접 건 조건주문 있음 → 그대로 둠"
                elif self.broker.real:
                    tag = "자동 손절·익절 없음 ⚠️ (--adopt 로 실행하면 봇이 걸고 관리)"
                else:
                    tag = "모의 계좌 기록에만 있음"
                lines.append(f"  · {nm}({code}) {int(h['qty'])}주 — 봇 관리 아님 · {tag}")
            head = f"[{MK_NAME[mk]}] 현금 {money(cur, cash)}"
            s = self.clock.session(mk)
            if sleeve.day and s and sleeve.day == s.day:
                head += (f" · 오늘({sleeve.day}) 손익 {money(cur, sleeve.day_pnl(self.prices(mk)), True)}"
                         f" ({sleeve.day_pct(self.prices(mk)):+.2%}) · 매수 {sleeve.entries_today}회"
                         + (" · 목표 달성🎯" if sleeve.target_hit else "") + (f" · ⛔ {sleeve.halted}" if sleeve.halted else ""))
            report.append(head + ("\n" + "\n".join(lines) if lines else "\n  · 보유 없음"))
        self._save()
        return "\n".join(report)

    def adopt(self, mk: str, code: str, h: dict) -> str:
        """원래 갖고 있던 종목을 봇이 맡음 (KEEP). 손익은 맡긴 시점 가격 기준, 당일 정리는 안 함."""
        scfg, sleeve = self.cfg.sleeve(mk), self.sleeve(mk)
        try:
            price = float(self.m.last_price(code))
        except Exception:
            price = float(h.get("price") or 0)
        if price <= 0:
            return f"  · {code}: 가격 조회 실패 → 맡지 않음"
        qty = int(h["qty"])
        name = h.get("name") or self.name(code)
        p = Position(code, name, price, qty, floor_px(mk, price * (1 - scfg.max_stop_pct)),
                     ceil_px(mk, price * (1 + 2 * scfg.max_stop_pct)), ceil_px(mk, price * (1 + 4 * scfg.max_stop_pct)),
                     now_kst().isoformat(timespec="minutes"), mode="KEEP", cost_basis=price, market=mk,
                     tp1_qty=split_tp1(qty, scfg.tp1_fraction),
                     reason=f"원래 보유 (평단 {fmt(mk, h.get('avg') or 0)}) → --adopt 로 봇이 관리")
        sleeve.positions[code] = p
        self.broker.protect(p, scfg.stop_limit_slip, 8)
        return (f"  · {self._order_line(mk, p)} · 봇이 맡음 (원래 평단 {fmt(mk, h.get('avg') or 0)}, "
                f"손익은 지금 가격 기준) — 다음 판단 때 Claude 가 손절·익절가 조정 가능")

    def sync_holdings(self, market: str) -> None:
        """(실거래) 장중 5분마다: 토스 앱에서 직접 팔았으면 봇 기록도 맞춤."""
        sleeve = self.sleeve(market)
        if not self.broker.real or not sleeve.positions:
            return
        try:
            held = self.broker.positions(market)
        except Exception:
            return
        for code, p in list(sleeve.positions.items()):
            have = int(held.get(code, {}).get("qty", 0))
            if have >= p.qty or code in getattr(self.broker, "pending", {}):
                continue
            exits, _ = self.broker.poll_exits(p, self.prices(market).get(code, 0), self.cfg.sleeve(market))
            self._handle_exits(market, code, exits)              # 서버 손절·익절 체결분 먼저 반영
            p = sleeve.positions.get(code)
            if not p or have >= p.qty or any(g.get("triggered") and g["triggered"] not in p.seen for g in p.orders):
                continue
            if have <= 0:
                self.broker.unprotect(p)
                del sleeve.positions[code]
                self.notify.send(f"ℹ️ {p.name}({code}) 계좌에 없음 → 봇 관리 목록에서 제외 (직접 매도한 것으로 봄)")
            else:
                self.notify.send(f"ℹ️ {p.name}({code}) 실제 보유 {have}주 (봇 기록 {p.qty}주) → 맞추고 손절·익절 다시 등록")
                p.qty = have
                self.reprotect(market, code, 1 if p.mode == "DAY" else 8)
        self._save()

    def run_forever(self, sleep=_time.sleep, adopt: bool = False) -> None:
        resumed = self.state_path.exists()
        cd = parse_stamp(self.state.codex_cooldown_until if self.cfg.codex.primary else self.state.claude_cooldown_until)
        if self.agent and cd and cd > now_kst():
            self.agent.cooldown_until = cd
        mode = "⚠️ 실거래 (토스증권 실제 계좌)" if self.broker.real else "🧪 모의투자 (가짜돈, 실제 주문 없음)"
        lines = [f"🤖 주식 봇 시작 · {mode}", f"시세: {self.m.name}",
                 f"판단: {self.agent.status if self.agent else '없음'}",
                 "전략: " + ("⚡ 초단타 (미장 종목 수는 위험 예산으로 제한, 총자산 비례 배분, 합산 손절 예산 0.75%)" if self.cfg.strategy == "scalp"
                            else "🏃 이익 길게 (동시 4종목·1/3 익절·3R)") + " — 초단타 끄기: --runner"]
        for mk in self.cfg.markets:
            s = self.clock.session(mk)
            src = self.clock.source.get(mk, "")
            lines.append(f"{MK_NAME[mk]}: " + (f"다음 장 {s.open:%m-%d %H:%M}~{s.close:%H:%M} ({src})" + self._after_note(mk, s)
                                               if s else "24시간 안에 장 없음 (휴장)"))
        lines.append("자금: 원화 잔고 → 국장, 달러 잔고 → 미장 (진입 금액은 잔고의 % 로 자동 계산)")
        lines.append("🔄 이전 기록에서 이어서 진행 — 계좌 확인 결과:" if resumed else "🆕 첫 실행 — 계좌 확인 결과:")
        lines.append(self.reconcile(adopt))
        now0 = now_kst()
        live = [mk for mk in self.cfg.markets if self.clock.open_now(mk, now0) or self.ext_now(mk, now0)]
        self._kick = set(live)
        lines.append(f"🧠 켜자마자 판단 시작: {', '.join(MK_NAME[m] for m in live)}" if live else
                     "🧠 지금 열린 장이 없음 → 다음 장(또는 데이·프리·애프터마켓) 시작 때 바로 판단")
        lines.append(f"📝 실시간 로그 (메모장으로 열기): {self.notify.path}")
        self.notify.send("\n".join(lines))
        print(self.write_balance(), flush=True)
        self.notify.send(self.status_line(), push=False)
        while True:
            now = now_kst()
            try:
                self.tick(now)
            except Exception as e:
                self.notify.send(f"⚠️ 실행 오류: {e}")
            last = self.notify.live.last
            if last and now - last >= timedelta(minutes=30):            # 30분 동안 조용하면 상태 한 줄
                self.notify.send(self.status_line(now), push=False)
            holding = any(self.sleeve(mk).positions for mk in self.cfg.markets)
            watching = any(self.plans.values()) or holding or self._busy()
            us_open = "US" in self.cfg.markets and self.cfg.us_scan and "US" in self._open_sessions
            idle = self.cfg.scanner("US").every_sec if us_open else 30
            sleep(3 if self.cfg.codex.primary and watching else 10 if watching else idle)

