"""미장 운영 시 관측한 후보와 정규장 1분봉으로 재현하는 스캐너 전략 비교."""
import json
import math
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

from .brackets import net_exit_price
from .broker import FEES, SLIPPAGE
from .config import Config, apply_scalp
from .journal import FILE, load, round_trips
from .models import Candle
from .net import now_kst
from .px import ceil_px, floor_px
from .scanner import LOOKBACK, RECENT, scan_bars

MINUTE = timedelta(minutes=1)
@dataclass(frozen=True)
class Allocation:
    label: str
    slots: int | None
    per_trade: float
    risk_cap: float
    weight: float
    exposure: float
    max_hold_min: int | None = 15


BASELINE = Allocation("기존 1종목", 1, .0025, .0025, .10, .20)
SPLIT = Allocation("2종목 · 같은 총위험", 2, .00125, .0025, .10, .20)


def allocations(cfg):
    us = cfg.us
    return (BASELINE, SPLIT, Allocation("운영 배분 · 보통 등급", us.max_positions, us.risk_per_trade,
                                      us.max_open_risk, us.tiers["normal"][1], us.max_exposure_pct, max_hold_min=None))



def record_candidates(home, session, observed, candidates):
    folder = home / "us_replay"
    folder.mkdir(exist_ok=True)
    with closing(sqlite3.connect(folder / f"{session.day}.sqlite3")) as db, db:
        db.execute("CREATE TABLE IF NOT EXISTS ranks (ts TEXT PRIMARY KEY, start TEXT, end TEXT, symbols TEXT)")
        db.execute("INSERT OR REPLACE INTO ranks VALUES (?,?,?,?)",
                   (observed.isoformat(), session.open.isoformat(), session.close.isoformat(),
                    json.dumps(candidates, ensure_ascii=False)))


def _day(path, market, now):
    with closing(sqlite3.connect(path)) as db:
        rows = list(db.execute("SELECT ts,start,end,symbols FROM ranks ORDER BY ts"))
        if not rows:
            return None
        start, end = map(datetime.fromisoformat, rows[0][1:3])
        if now < end + MINUTE:
            return None
        ranks = [(datetime.fromisoformat(r[0]), json.loads(r[3])) for r in rows]
        db.execute("CREATE TABLE IF NOT EXISTS series (symbol TEXT PRIMARY KEY, candles TEXT)")
        data = dict(db.execute("SELECT symbol,candles FROM series"))
        symbols = {sym for _, ranked in ranks for sym in ranked}
        for sym in sorted(symbols - data.keys()):
            if market is None:
                break
            try:
                bars = market.session_minutes(sym, start, end)
            except (OSError, RuntimeError, ValueError, KeyError) as err:
                print(f"분봉 조회 보류 {path.stem} {sym} ({type(err).__name__})", flush=True)
                continue
            if bars:
                data[sym] = json.dumps([[c.ts.isoformat(), c.open, c.high, c.low, c.close, c.volume]
                                       for c in bars], separators=(",", ":"))
                with db:
                    db.execute("INSERT OR REPLACE INTO series VALUES (?,?)", (sym, data[sym]))
        series = {}
        for sym, blob in data.items():
            bars = [Candle(datetime.fromisoformat(t), *ohlcv) for t, *ohlcv in json.loads(blob)]
            series[sym] = {b.ts: b for b in bars if start <= b.ts < end and b.volume > 0
                           and 0 < b.low <= min(b.open, b.close) <= max(b.open, b.close) <= b.high}
        return start, end, ranks, series, len(symbols - series.keys())


@dataclass
class Holding:
    qty: int
    cost: float
    stop: float
    target: float
    at: datetime
    risk: float


def signals(start, end, ranks, series, cfg):
    """다음 분 시가에 사용할 수 있었던 신호만 만든다. 순위 스냅샷은 5분 동안 유효."""
    volume = dict.fromkeys(series, 0.0)
    index = 0
    active = []
    seen_at = start - timedelta(days=1)
    t = start
    result = {}
    while t < end:
        for symbol, bars in series.items():
            prev = bars.get(t - MINUTE)
            if prev:
                volume[symbol] += prev.value
        while index < len(ranks) and ranks[index][0] < t:
            seen_at, active = ranks[index]
            index += 1
        if (start + MINUTE * cfg.us_filter.no_entry_first_min <= t < end - MINUTE * cfg.us_filter.last_entry_before_close_min
                and t - seen_at <= 5 * MINUTE):
            for sym in active:
                bars = series.get(sym, {})
                if volume.get(sym, 0) < cfg.us.min_amount or t not in bars:
                    continue
                window = [bars.get(t - i * MINUTE) for i in range(LOOKBACK + RECENT, 0, -1)]
                if all(window) and scan_bars(window, cfg.scan.vol_mult, cfg.scan.max_jump):
                    result.setdefault(t, []).append((sym, window[-1].close))
        t += MINUTE
    return result


def simulate(day, entries, capital, allocation, cfg):
    start, end, _, series, _ = day
    fee, slip = FEES["US"], SLIPPAGE["US"]
    sell_rate = fee + cfg.us.sell_levy
    cash, held, stopped, trades = capital, {}, set(), []
    t = start
    halted = False
    last_price = {}
    while t < end:
        for sym in held:
            bar = series[sym].get(t)
            if bar:
                last_price[sym] = bar.open
        invested = sum(p.cost for p in held.values())
        equity = cash + sum(last_price[sym] * p.qty for sym, p in held.items())
        halted |= equity <= capital * (1 - cfg.us.daily_loss_limit)
        for sym, signal_close in entries.get(t, []):
            full = allocation.slots is not None and len(held) >= allocation.slots
            if halted or full or len(trades) + len(held) >= cfg.guard.max_entries_per_day:
                break
            if sym in held or sym in stopped:
                continue
            price = ceil_px("US", series[sym][t].open * (1 + slip))
            if price > signal_close * 1.003 or price < cfg.us_filter.min_price:
                continue
            stop = floor_px("US", price * 0.98)  # 동일한 2% 기준으로 보유 슬롯의 효과만 비교
            unit = price * (1 + fee)
            loss = unit - floor_px("US", stop * (1 - cfg.us.stop_limit_slip)) * (1 - sell_rate)
            limit = min(cash, equity * allocation.weight, equity * allocation.exposure - invested)
            per_trade = equity * allocation.per_trade
            room = equity * allocation.risk_cap - sum(p.risk for p in held.values())
            qty = math.floor(min(limit / unit, per_trade / loss, room / loss))
            if qty <= 0:
                continue
            cost = price * qty + round(price * qty * fee, 2)
            if cost > cash:
                continue
            target = net_exit_price(cost / qty, qty, cfg.us.net_target, sell_rate)
            held[sym] = Holding(qty, cost, stop, target, t, qty * loss)
            cash -= cost
            invested += cost
            last_price[sym] = price
        # 같은 분봉의 고저 순서는 알 수 없어 손절을 우선. 그 매도대금은 다음 분부터 쓴다.
        for sym, p in list(held.items()):
            bar = series[sym].get(t)
            if not bar:
                continue
            timed_exit = (t - p.at >= allocation.max_hold_min * MINUTE if allocation.max_hold_min is not None
                          else t >= end - cfg.us_filter.exit_before_close_min * MINUTE)
            if timed_exit:
                px = floor_px("US", bar.open * (1 - slip))
            elif bar.low <= p.stop:
                px = floor_px("US", min(bar.open, p.stop) * (1 - slip))
                stopped.add(sym)
            elif bar.high >= p.target:
                px = p.target
            else:
                last_price[sym] = bar.close
                continue
            proceeds = px * p.qty - round(px * p.qty * sell_rate, 2)
            cash += proceeds
            trades.append((t, proceeds - p.cost))
            del held[sym]
        t += MINUTE
    return trades, len(held)


def statistics(trades):
    if not trades:
        return "0건 · 산출 대기"
    wins = [p for _, p in trades if p > 0]
    losses = [-p for _, p in trades if p < 0]
    gains, lost = sum(wins), sum(losses)
    groups = {}
    for t, pnl in trades:
        groups[t] = groups.get(t, 0) + pnl
    equity = peak = drawdown = 0.0
    for t in sorted(groups):
        equity += groups[t]
        peak = max(peak, equity)
        drawdown = max(drawdown, peak - equity)
    n = len(trades)
    payoff = f"{(gains/len(wins))/(lost/len(losses)):.2f}" if wins and losses else "—"
    pf = f"{gains/lost:.2f}" if losses else "—"
    return (f"{n}건 · 승률 {len(wins)/n:.1%} · 손익비 {payoff} · PF {pf} · "
            f"거래당 ${equity/n:+.2f} · 순손익 ${equity:+.2f} · 실현 최대낙폭 ${drawdown:.2f}")


def report(home: Path, days=14, capital=2000.0, market=None, now=None):
    now = now or now_kst()
    cfg = apply_scalp(Config())
    # KST 정오를 미장 정규장 거래일 구분 기준으로 사용 (자정 이후 청산도 전날 세션).
    day = (now - timedelta(hours=12)).date()
    since = day - timedelta(days=days - 1)
    actual, carries = [], []
    for trade in round_trips(load(home / FILE)):
        t = datetime.fromisoformat(trade["exit_time"])
        if trade["market"] == "US" and since <= (t - timedelta(hours=12)).date() <= day and t <= now:
            actual.append((t, trade["pnl"]))
            if (trade["exits"][-1].get("review") or {}).get("carry_until_day"):
                carries.append((t, trade["pnl"]))
    lines = [f"미장 {since} ~ {day} · USD", ("모의" if home.name == "test" else "운영") + " 일지의 미장 완료 거래  " + statistics(actual)]
    lines.append("익일 보유 승인 후 완료 거래  " + statistics(carries))
    variants = allocations(cfg)
    results = [[] for _ in variants]
    goal_hits = [0] * len(variants)
    missing = sessions = observed_minutes = possible_minutes = 0
    unclosed = [0] * len(variants)
    for path in sorted((home / "us_replay").glob("*.sqlite3")):
        if not since.isoformat() <= path.stem <= day.isoformat():
            continue
        session = _day(path, market, now)
        if not session:
            continue
        sessions += 1
        missing += session[-1]
        start, end, ranks, _, _ = session
        possible = set(range(cfg.us_filter.no_entry_first_min,
                             int((end - start) / MINUTE) - cfg.us_filter.last_entry_before_close_min))
        observed = set()
        for timestamp, _ in ranks:
            first = int((timestamp - start) // MINUTE) + 1
            observed.update(range(first, first + 5))
        possible_minutes += len(possible)
        observed_minutes += len(possible & observed)
        entries = signals(*session[:4], cfg)
        for i, allocation in enumerate(variants):
            trades, open_count = simulate(session, entries, capital, allocation, cfg)
            results[i].extend(trades)
            unclosed[i] += open_count
            if sum(pnl for _, pnl in trades) >= capital * cfg.us.daily_target and not open_count:
                goal_hits[i] += 1
    lines.append(f"분봉 스캐너 백테스트 · 마감 {sessions}세션 · 세션별 시작금 ${capital:,.2f} · 분봉 미수집 {missing}종목·일")
    lines.append(f"후보 관측 유효 구간 {observed_minutes}/{possible_minutes}분 · 분봉 가정 체결, AI 심사·익일 보유·호가 잔량 미반영")
    for i, allocation in enumerate(variants):
        lines.append(f"{allocation.label}  {statistics(results[i])} · 일간 +2% 마감 {goal_hits[i]}/{sessions}일 · 청산 미확인 {unclosed[i]}건")
    if missing or any(unclosed):
        lines.append("미수집 또는 미청산 표본 있음 · 비교 결과 불완전")
    return "\n".join(lines)
