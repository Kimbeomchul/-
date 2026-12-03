"""최근 1년 일봉으로 전략 엔진 + 리스크 관리를 '실시간처럼' 재현하는 백테스트.

분봉 1년치는 무료로 구할 수 없어서 일봉 OHLC로 장중을 근사한다.
- 장전 선별/수량 계산/15시 스윙 판단 → 실제 엔진 함수(kstock_bot.strategy, risk)를 그대로 호출
- 진입: '전일고가 돌파' 셋업. 시가가 전일고가 이하 → 돌파 순간(전일고가+1호가) 체결,
        시가가 전일고가~+2% → 시가 체결, +2% 넘게 갭상승 → 추격 금지로 패스
  (VWAP 눌림 셋업은 분봉이 있어야 해서 재현 불가 → 제외)
- 장중 경로: 양봉이면 시가→저가→고가→종가, 음봉이면 시가→고가→저가→종가로 가정 (중립)
             보수 모드: 같은 날 손절·익절 둘 다 닿으면 무조건 손절 먼저
- 그날 신호 판단에 쓰는 정보는 전부 '그 시점에 알 수 있던 것'만 사용 (전일까지 일봉·수급·뉴스, 당일 지수 시가)
"""
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Dict, List, Optional

import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from kstock_bot.config import Config                       # noqa: E402
from kstock_bot.indicators import ceil_tick, floor_tick, tick_size  # noqa: E402
from kstock_bot.models import Candle, Position, StockInfo  # noqa: E402
from kstock_bot.risk import position_size                  # noqa: E402
from kstock_bot.strategy import build_watchlist, screen_daily, stop_after_tp1, swing_decision, take_profits, tp1_qty  # noqa: E402

CACHE = Path(__file__).parent / "cache"
START, END = pd.Timestamp("2025-12-03"), pd.Timestamp("2026-12-02")

BUY_COST = 0.00015 + 0.001            # 수수료 0.015% + 슬리피지 0.1%
SELL_COST = 0.00015 + 0.0020 + 0.001  # 수수료 + 거래세 0.20% + 슬리피지 0.1%

POS_WORDS = ["수주", "공급계약", "공급 계약", "단일판매", "계약 체결", "계약체결", "흑자전환", "흑자 전환",
             "최대 실적", "사상 최대", "최대실적", "어닝 서프라이즈", "호실적", "실적 개선", "목표가 상향",
             "목표주가 상향", "투자의견 상향", "품목허가", "승인", "임상 성공", "기술이전", "기술수출",
             "자사주 매입", "자사주 소각", "자사주매입", "배당 확대", "MOU", "업무협약", "독점", "선정",
             "납품", "양산", "증설", "투자 유치"]
NEG_WORDS = ["유상증자", "전환사채", "CB 발행", "적자전환", "적자 전환", "적자 지속", "어닝 쇼크", "어닝쇼크",
             "실적 부진", "목표가 하향", "목표주가 하향", "투자의견 하향", "소송", "횡령", "배임",
             "감사의견", "상장폐지", "거래정지", "관리종목", "불성실공시", "리콜", "임상 실패", "철회",
             "압수수색", "블록딜", "오버행", "과징금", "제재"]
POS_RE, NEG_RE = re.compile("|".join(map(re.escape, POS_WORDS))), re.compile("|".join(map(re.escape, NEG_WORDS)))


# ------------------------------------------------------------------ 데이터 로딩
@dataclass
class Data:
    universe: pd.DataFrame
    bars: Dict[str, pd.DataFrame]
    candles: Dict[str, List[Candle]]
    pos: Dict[str, Dict[pd.Timestamp, int]]
    flows: Dict[str, pd.DataFrame]
    index: Dict[str, pd.DataFrame]
    news: Dict[str, pd.DataFrame] = field(default_factory=dict)


def load() -> Data:
    u = pd.read_csv(CACHE / "universe.csv", dtype={"code": str})
    bars, candles, pos, flows = {}, {}, {}, {}
    for code in u.code:
        df = pd.read_csv(CACHE / "daily" / f"{code}.csv", parse_dates=["date"])
        df = df[df.date <= END].reset_index(drop=True)
        bars[code] = df
        candles[code] = [Candle(r.date, r.open, r.high, r.low, r.close, r.volume) for r in df.itertuples()]
        pos[code] = {d: i for i, d in enumerate(df.date)}
        f = pd.read_csv(CACHE / "flows" / f"{code}.csv", parse_dates=["date"]).set_index("date")
        f["net_value"] = (f.foreign + f.organ) * f.close
        flows[code] = f
    index = {m: pd.read_csv(CACHE / f"index_{m}.csv", parse_dates=["date"]).set_index("date") for m in ("KOSPI", "KOSDAQ")}
    return Data(u, bars, candles, pos, flows, index)


def load_news(data: Data, codes) -> None:
    for code in codes:
        p = CACHE / "news" / f"{code}.csv"
        if p.exists():
            n = pd.read_csv(p, dtype={"dt": str}).dropna()
            n["ts"] = pd.to_datetime(n.dt, format="%Y%m%d%H%M")
            data.news[code] = n


# ------------------------------------------------------------------ 피처
def flow_3d(data: Data, code: str, day: pd.Timestamp) -> Optional[float]:
    """D-3 ~ D-1 외인+기관 순매수 금액 합 (D일 장전에 알 수 있는 값)."""
    f = data.flows.get(code)
    if f is None:
        return None
    prev = f[f.index < day].tail(3)
    return float(prev.net_value.sum()) if len(prev) == 3 else None


def news_tag(data: Data, code: str, day: pd.Timestamp, prev_day: pd.Timestamp) -> str:
    """전일 09:00 ~ 당일 09:00 뉴스 제목으로 호재/악재 판단. 데이터가 그 날짜까지 없으면 '미확인'."""
    n = data.news.get(code)
    if n is None or n.empty or n.ts.min() > prev_day + pd.Timedelta(hours=9):
        return "미확인"
    w = n[(n.ts >= prev_day + pd.Timedelta(hours=9)) & (n.ts < day + pd.Timedelta(hours=9))]
    pos = sum(bool(POS_RE.search(t)) for t in w.title)
    neg = sum(bool(NEG_RE.search(t)) for t in w.title)
    if neg > 0 and neg >= pos:
        return "악재"
    if pos > 0:
        return "호재"
    return "뉴스없음/중립"


# ------------------------------------------------------------------ 장중 경로 시뮬레이션
@dataclass
class Trade:
    code: str
    name: str
    market: str
    entry_date: pd.Timestamp
    entry: float
    qty: int
    stop: float
    tp1: float
    tp2: float
    flow3: Optional[float]
    news: str
    pos: Position = None
    exits: list = field(default_factory=list)   # (date, price, qty, reason)
    swing: bool = False
    exit_date: pd.Timestamp = None

    @property
    def open_qty(self) -> int:
        return self.qty - sum(e[2] for e in self.exits)

    @property
    def pnl(self) -> float:
        cost_in = self.entry * self.qty * (1 + BUY_COST)
        out = sum(p * q * (1 - SELL_COST) for _, p, q, _ in self.exits)
        return out - cost_in

    @property
    def risk_won(self) -> float:
        return (self.entry - self.stop) * self.qty

    @property
    def r_multiple(self) -> float:
        return self.pnl / self.risk_won if self.risk_won > 0 else 0.0


def walk(t: Trade, day, waypoints: List[float], conservative: bool, lo: float, hi: float, cfg: Config = None) -> None:
    """가격이 waypoints 순서대로 움직였다고 보고 손절/익절 체결."""
    p = t.pos
    cfg = cfg or Config()
    if conservative and t.open_qty > 0 and lo <= p.stop:
        t.exits.append((day, p.stop, t.open_qty, "손절"))
        return
    for a, b in zip(waypoints[:-1], waypoints[1:]):
        if t.open_qty <= 0:
            return
        if b > a:   # 상승 구간: 익절 체크
            if not p.tp1_done and a < p.tp1 <= b:
                t.exits.append((day, p.tp1, tp1_qty(t.open_qty, cfg), "익절1"))
                p.tp1_done, p.stop = True, stop_after_tp1(p, cfg)
            if t.open_qty > 0 and a < p.tp2 <= b:
                t.exits.append((day, p.tp2, t.open_qty, "익절2"))
        elif b < a:  # 하락 구간: 손절 체크
            if b <= p.stop < a or (b <= p.stop and a <= p.stop):
                t.exits.append((day, min(p.stop, a), t.open_qty, "익절후 손절" if p.tp1_done else "손절"))


def day_path(o, h, l, c, start: float) -> List[float]:
    pts = [start] + ([l, h, c] if c >= o else [h, l, c])
    return pts


# ------------------------------------------------------------------ 메인 루프
def run(data: Data, variant: str = "A", conservative: bool = False, cfg: Config = None) -> dict:
    cfg = cfg or Config()
    days = [d for d in data.index["KOSPI"].index if START <= d <= END]
    info = {r.code: StockInfo(r.code, r.name, r.market) for r in data.universe.itertuples()}
    open_trades: List[Trade] = []
    closed: List[Trade] = []
    cash = float(cfg.risk.capital)
    equity_curve = []
    blocked_days = 0

    for di, day in enumerate(days):
        prev_day = data.index["KOSPI"].index[data.index["KOSPI"].index.get_loc(day) - 1]
        idx_gap = {m: data.index[m].loc[day, "open"] / data.index[m].loc[prev_day, "close"] - 1 for m in data.index}
        idx_chg = {m: data.index[m].loc[day, "close"] / data.index[m].loc[prev_day, "close"] - 1 for m in data.index}
        realized_today = 0.0

        # 1) 이월된 스윙 포지션 처리
        for t in list(open_trades):
            i = data.pos[t.code].get(day)
            if i is None:
                continue
            b = data.bars[t.code].iloc[i]
            p = t.pos
            if b.open <= p.stop:
                t.exits.append((day, b.open, t.open_qty, "갭하락 손절"))
            elif b.open >= p.tp2:
                t.exits.append((day, b.open, t.open_qty, "갭상승 익절"))
            else:
                walk(t, day, day_path(b.open, b.high, b.low, b.close, b.open), conservative, b.low, b.high, cfg)
            if t.open_qty > 0:
                p.swing_days += 1
                if p.swing_days >= cfg.swing.max_hold_days:
                    t.exits.append((day, b.close, t.open_qty, "스윙 기한"))

        # 2) 장전 관심종목 (전일까지 데이터)
        items = []
        for code, inf in info.items():
            i = data.pos[code].get(day)
            if i is None or i < 60:
                continue
            w = screen_daily(inf, data.candles[code][:i], cfg)
            if w:
                items.append(w)
        watch = build_watchlist(items, cfg)

        # 3) 진입
        held = {t.code for t in open_trades if t.open_qty > 0}
        free = cfg.risk.max_positions - len(held)
        new_trades = []
        for w in watch:
            if free <= 0:
                break
            if w.code in held or idx_gap[w.market] <= -0.01:
                continue
            f3 = flow_3d(data, w.code, day)
            if variant in ("B", "C") and (f3 is None or f3 <= 0):
                continue
            tag = news_tag(data, w.code, day, prev_day) if data.news else "미확인"
            if variant == "C" and tag == "악재":
                continue
            b = data.bars[w.code].iloc[data.pos[w.code][day]]
            ph = w.prev_high
            if b.open > ph * 1.02:
                continue                                   # 갭 추격 금지
            if b.open > ph:
                entry, start = floor_tick(b.open), b.open
            elif b.high > ph:
                entry = floor_tick(ph) + tick_size(ph)
                start = None
            else:
                continue
            if entry / w.prev_close - 1 > 0.08 or entry > b.high:
                continue
            stop_pct = min(max((entry - ph * 0.985) / entry, cfg.risk.min_stop_pct), cfg.risk.max_stop_pct)
            stop = ceil_tick(entry * (1 - stop_pct))
            R = entry - stop
            tp1, tp2 = take_profits(entry, stop, cfg)
            qty = position_size(entry, stop, cfg, cash)
            if qty <= 0:
                continue
            t = Trade(w.code, w.name, w.market, day, entry, qty, stop, tp1, tp2, f3, tag)
            t.pos = Position(w.code, w.name, entry, qty, stop, tp1, tp2, str(day.date()))
            cash -= entry * qty * (1 + BUY_COST)
            # 진입 이후 장중 경로
            if start is None:   # 시가 아래에서 돌파 → 돌파 이후 구간만
                pts = [entry, b.high, b.close] if b.close >= b.open else [entry, b.high, b.low, b.close]
                lo_after = b.close if b.close >= b.open else b.low
            else:
                pts = day_path(b.open, b.high, b.low, b.close, entry)
                lo_after = b.low
            walk(t, day, pts, conservative, lo_after, b.high, cfg)
            new_trades.append(t)
            free -= 1
        open_trades += new_trades

        # 4) 15:00 정리 vs 스윙 (실제 엔진 함수)
        for t in open_trades:
            if t.open_qty <= 0 or t.pos.mode == "SWING":
                continue
            i = data.pos[t.code][day]
            b = data.bars[t.code].iloc[i]
            today = [Candle(day, b.open, b.high, b.low, b.close, b.volume)]
            t.pos.qty = t.open_qty
            d = swing_decision(t.pos, today, data.candles[t.code][:i], idx_chg[t.market], cfg)
            if d.action == "SWING":
                t.pos.mode, t.pos.stop, t.swing = "SWING", d.new_stop, True
            else:
                t.exits.append((day, b.close, t.open_qty, "당일 정리"))

        # 5) 정산 / 평가
        for t in list(open_trades):
            got = [e for e in t.exits if e[0] == day]
            cash += sum(p * q * (1 - SELL_COST) for _, p, q, _ in got)
            if t.open_qty <= 0:
                t.exit_date = day
                realized_today += t.pnl
                open_trades.remove(t)
                closed.append(t)
        mtm = sum(data.bars[t.code].iloc[data.pos[t.code][day]].close * t.open_qty
                  for t in open_trades if day in data.pos[t.code])
        equity_curve.append((day, cash + mtm))
        if realized_today <= -cfg.risk.capital * cfg.risk.daily_loss_limit:
            blocked_days += 1

    return {"trades": closed, "equity": pd.Series(dict(equity_curve)), "open": open_trades,
            "blocked_days": blocked_days, "days": days}


def summarize(res: dict, capital: int = 3_000_000) -> dict:
    tr = res["trades"]
    eq = res["equity"]
    pnl = [t.pnl for t in tr]
    wins = [p for p in pnl if p > 0]
    losses = [p for p in pnl if p <= 0]
    dd = (eq / eq.cummax() - 1).min() if len(eq) else 0
    return {
        "거래수": len(tr),
        "승률": len(wins) / len(tr) if tr else 0,
        "평균수익(원)": sum(wins) / len(wins) if wins else 0,
        "평균손실(원)": sum(losses) / len(losses) if losses else 0,
        "손익비(PF)": sum(wins) / -sum(losses) if losses and sum(losses) < 0 else float("inf"),
        "평균R": sum(t.r_multiple for t in tr) / len(tr) if tr else 0,
        "총손익(원)": eq.iloc[-1] - capital if len(eq) else 0,
        "수익률": eq.iloc[-1] / capital - 1 if len(eq) else 0,
        "MDD": dd,
        "스윙전환": sum(t.swing for t in tr),
    }
